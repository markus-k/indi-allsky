try:
    from authlib.integrations.flask_client import OAuth
    oauth = OAuth()
except ModuleNotFoundError:
    oauth = None
