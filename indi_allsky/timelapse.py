import os
import time
from pathlib import Path
import subprocess
import psutil
import logging

from . import timelapse_preprocessor
from .exceptions import TimelapseException


logger = logging.getLogger('indi_allsky')



class TimelapseGenerator(object):

    ### System default
    ffmpeg_bin = 'ffmpeg'

    ### jellyfin-ffmpeg
    #ffmpeg_bin = '/usr/lib/jellyfin-ffmpeg/ffmpeg'


    ### x264 buffers a lot of uncompressed frames, by default more than 2.5GB for a 12MP image
    ### Measured with ffmpeg 7.1 and 4 cores
    x264_memory_profiles = (
        # bytes per pixel, half size, options
        (240, False, []),  # default
        (105, False, ['-x264-params', 'sliced-threads=1:rc-lookahead=10']),  # same quality
        (55, False, ['-tune', 'zerolatency']),  # slightly lower quality
        (31, True, ['-x264-params', 'sliced-threads=1:rc-lookahead=10']),
        (18, True, ['-tune', 'zerolatency']),
    )

    # decoded images waiting to be scaled
    scale_bytes_per_pixel = 12

    # these would conflict with or be overridden by the memory options
    x264_user_options = ('-tune', '-x264-params', '-x264opts', '-rc-lookahead')


    def __init__(
        self,
        config,
        skip_frames=0,
        pre_processor_class='standard',
    ):
        self.config = config
        self.skip_frames = skip_frames

        self._codec = 'libx264'
        self._framerate = 25
        self._bitrate = '5000k'
        self._vf_scale = ''
        self._video_filter = ''
        self._ffmpeg_extra_options = ''


        pp_class = getattr(timelapse_preprocessor, pre_processor_class)
        self._pre_processor = pp_class(self.config)


    @property
    def codec(self):
        return self._codec

    @codec.setter
    def codec(self, new_codec):
        self._codec = str(new_codec)

    @property
    def framerate(self):
        return self._framerate

    @framerate.setter
    def framerate(self, new_framerate):
        self._framerate = float(new_framerate)

    @property
    def bitrate(self):
        return self._bitrate

    @bitrate.setter
    def bitrate(self, new_bitrate):
        self._bitrate = str(new_bitrate)

    @property
    def vf_scale(self):
        return self._vf_scale

    @vf_scale.setter
    def vf_scale(self, new_vf_scale):
        self._vf_scale = str(new_vf_scale)

    @property
    def video_filter(self):
        return self._video_filter

    @video_filter.setter
    def video_filter(self, new_video_filter):
        self._video_filter = str(new_video_filter)

    @property
    def ffmpeg_extra_options(self):
        return self._ffmpeg_extra_options

    @ffmpeg_extra_options.setter
    def ffmpeg_extra_options(self, new_ffmpeg_extra_options):
        self._ffmpeg_extra_options = str(new_ffmpeg_extra_options)


    @property
    def pre_processor(self):
        return self._pre_processor


    def _getMemoryOptions(self, file_list):
        """Reduce the memory used by x264 if it needs more than a third of the system memory

        Returns the ffmpeg input options and output options
        """
        if self.codec != 'libx264':
            return [], []

        if any(o in self.x264_user_options for o in self.ffmpeg_extra_options.split()):
            return [], []


        try:
            image_size, video_size = self._getVideoSize(file_list[0])
        except (IndexError, OSError) as e:
            logger.error('Unable to detect timelapse image size: %s', str(e))
            return [], []


        memory_limit = psutil.virtual_memory().total / 3

        memory_scale = 0
        if video_size != image_size:
            memory_scale = image_size[0] * image_size[1] * self.scale_bytes_per_pixel


        # The jpeg decoder can directly output half size images.  The result must be divisible by 2
        half_size_supported = (
            not self.vf_scale
            and not self.video_filter
            and self.pre_processor.image_file_type in ('jpg', 'jpeg')
            and image_size[0] % 4 == 0
            and image_size[1] % 4 == 0
        )


        for bytes_per_pixel, half_size, options in self.x264_memory_profiles:
            if half_size and not half_size_supported:
                break

            profile = (half_size, options)
            memory_estimate = (video_size[0] * video_size[1] * bytes_per_pixel) + memory_scale
            if memory_estimate < memory_limit:
                break


        half_size, options = profile

        if options:
            logger.warning(
                'Not enough memory for default x264 options, using %s (estimated %d MB)',
                ' '.join(options),
                memory_estimate / 1024 / 1024,
            )

        if half_size:
            logger.warning('Timelapse is reduced to half size, set FFMPEG scaling to select a different size')
            return ['-lowres', '1'], list(options)

        return [], list(options)


    def _getVideoSize(self, image_file):
        """Returns the size of the image and the size of the video"""
        from PIL import Image

        with Image.open(str(image_file)) as img:  # only reads the header
            width, height = img.size


        if self.video_filter:
            # unknown output size, assume it is not scaled
            return (width, height), (width, height)


        try:
            scale_width, scale_height = [int(x) for x in self.vf_scale.split(':')]
        except ValueError:
            # not scaled or an ffmpeg expression
            return (width, height), (width, height)


        # zero or negative values are calculated by ffmpeg
        if scale_width <= 0 and scale_height <= 0:
            return (width, height), (width, height)
        elif scale_width <= 0:
            scale_width = int(width * scale_height / height)
        elif scale_height <= 0:
            scale_height = int(height * scale_width / width)

        return (width, height), (scale_width, scale_height)


    def generate(self, video_file, file_list, preserve_order=False):
        video_file_p = Path(video_file)

        if preserve_order:
            file_list_ordered = list(file_list)
        else:
            # Exclude empty files
            file_list_nonzero = filter(lambda p: p.stat().st_size != 0, file_list)

            # Sort by timestamp
            file_list_ordered = sorted(file_list_nonzero, key=lambda p: p.stat().st_mtime)


        if self.skip_frames:
            logger.warning('Skipping %d frames for timelapse', self.skip_frames)
            file_list_ordered = file_list_ordered[self.skip_frames:]


        # process images
        self.pre_processor.main(file_list_ordered)
        seqfolder = self.pre_processor.seqfolder


        memory_input_options, memory_output_options = self._getMemoryOptions(file_list_ordered)


        start = time.time()

        cmd = [self.ffmpeg_bin]


        # add codec options
        if self.codec in ['h264_qsv']:
            ### Intel QSV
            cmd.extend(['-init_hw_device', 'qsv=hw', '-filter_hw_device', 'hw'])
        elif self.codec in ['h264_nvenc']:
            ### Nvidia NVENC
            #cmd.extend([])  # nothing to add currently
            pass
        elif self.codec in ['h264_vaapi']:
            ### AMD VAAPI
            #cmd.extend([])  # nothing to add currently
            pass


        cmd.extend([
            '-y',
            '-loglevel', 'level+error',
            '-r', '{0:0.2f}'.format(self.framerate),
            '-f', 'image2',
        ])

        cmd.extend(memory_input_options)

        cmd.extend([
            #'-start_number', '0',
            #'-pattern_type', 'glob',
            '-i', '{0:s}/%05d.{1:s}'.format(str(seqfolder), self.pre_processor.image_file_type),
            '-c:v', '{0:s}'.format(self.codec),
            '-b:v', '{0:s}'.format(self.bitrate),
            #'-filter:v', 'setpts=50*PTS',
            '-pix_fmt', 'yuv420p',
            '-movflags', '+faststart',
        ])


        # add video filter if defined
        if self.video_filter:
            logger.warning('Setting FFMPEG video filter: %s', self.video_filter)
            cmd.append('-vf')
            cmd.append(self.video_filter)
        elif self.vf_scale:
            logger.warning('Setting FFMPEG scaling option: %s', self.vf_scale)
            cmd.append('-vf')
            cmd.append('scale={0:s}'.format(self.vf_scale))


        cmd.extend(memory_output_options)


        # add extra options
        if self.ffmpeg_extra_options:
            cmd.extend(self.ffmpeg_extra_options.split(' '))


        # finally add filename
        cmd.append('{0:s}'.format(str(video_file_p)))

        logger.info('FFmpeg command: %s', ' '.join(cmd))


        ffmpeg_env = dict()
        if self.config.get('TIMELAPSE', {}).get('FFMPEG_REPORT'):
            home_dir = Path(os.environ['HOME'])
            logger.warning('*** FFMPEG debug report will be generated in %s ***', home_dir)
            ffmpeg_env['FFREPORT'] = 'file={0:s}/ffmpeg-report-%t.log'.format(str(home_dir))


        try:
            ffmpeg_subproc = subprocess.run(
                cmd,
                env=ffmpeg_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                preexec_fn=lambda: os.nice(19),
                check=True
            )
            elapsed_s = time.time() - start
            logger.info('Timelapse generated in %0.4f s', elapsed_s)

            for line in ffmpeg_subproc.stdout.decode().split('\n'):
                logger.info('ffmpeg: %s', line)
        except subprocess.CalledProcessError as e:
            elapsed_s = time.time() - start

            logger.info('FFMPEG ran for %0.4f s', elapsed_s)
            logger.error('FFMPEG failed to generate timelapse, return code: %d', e.returncode)

            for line in e.stdout.decode().split('\n'):
                logger.error('ffmpeg: %s', line)

            ### Check if video file was created
            if video_file_p.is_file():
                logger.error('FFMPEG created broken video file, cleaning up')
                video_file_p.unlink()

            raise TimelapseException('FFMPEG return code %d', e.returncode)


        # set default permissions
        video_file_p.chmod(0o644)

