from whitenoise.storage import CompressedManifestStaticFilesStorage


class StaticFilesStorage(CompressedManifestStaticFilesStorage):
    """
    Adds a hash of each file's contents to its name, but leaves a reference
    to a missing file as it is rather than failing collectstatic (e.g.
    wagtail_json_widget's jsoneditor.min.js points at a .map file it doesn't
    ship)
    """

    def hashed_name(self, name, content=None, filename=None):
        try:
            return super().hashed_name(name, content, filename)
        except ValueError:
            return name
