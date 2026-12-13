import importlib

from ..logger import logger
from ..molior.configuration import Configuration

auth_backend = None


class Auth:

    def init(self):
        global auth_backend
        if auth_backend:
            return True
        cfg = Configuration()
        try:
            plugin = cfg.auth_backend
        except Exception:
            pass

        logger.info("loading auth_backend: %s", plugin)
        if plugin == "db":
            try:
                module = importlib.import_module(".auth.db", package="molior")
                auth_backend = module.AuthBackend()
            except Exception as exc:
                logger.error("error loading auth_backend plugin '%s'", plugin)
                logger.exception(exc)
                return False
            return True

        # handle plugins
        try:
            module = importlib.import_module(".auth.%s" % plugin, package="molior")
            auth_backend = module.AuthBackend()
        except Exception as exc:
            logger.error("error loading auth_backend plugin '%s'", plugin)
            logger.exception(exc)
            return False
        return True

    def login(self, user, password):
        global auth_backend
        if not auth_backend:
            return False
        return auth_backend.login(user, password)

    def add_user(self, username, password, email, is_admin, firstname=None, lastname=None):
        global auth_backend
        if not auth_backend:
            return False
        if not hasattr(auth_backend, "add_user"):
            return False
        return auth_backend.add_user(username, password, email, is_admin, firstname, lastname)

    def edit_user(self, user_id, password, email, is_admin, firstname=None, lastname=None):
        """Changes the given fields of a user, None leaves a field unchanged."""
        global auth_backend
        if not auth_backend:
            return False
        if not hasattr(auth_backend, "edit_user"):
            return False
        return auth_backend.edit_user(user_id, password, email, is_admin, firstname, lastname)

    def delete_user(self, user_id):
        global auth_backend
        if not auth_backend:
            return False
        if not hasattr(auth_backend, "delete_user"):
            return False
        return auth_backend.delete_user(user_id)
