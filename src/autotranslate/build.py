"""Build the plugin with explicit, optional deployment metadata."""
import argparse
import json
from pathlib import Path
from urllib.parse import urlsplit
import zipfile


def build(output, deployment=None):
    source = Path(__file__).parent / "plugin"
    settings = {"default_backend": "", "update_url": "", "prefetch": None}
    if deployment is not None:
        settings = json.loads(Path(deployment).read_text())
        for key in ("default_backend", "update_url"):
            value = settings[key]
            parsed = urlsplit(value)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError(key + " must be an explicit HTTPS URL without credentials")
        prefetch = settings.get("prefetch")
        if prefetch is not None and (not isinstance(prefetch, dict) or
                type(prefetch.get("enabled")) is not bool or
                any(type(prefetch.get(key)) is not int or prefetch[key] < 1 for key in ("recentLimit", "minFreeBytes"))):
            raise ValueError("Prefetch requires explicit enabled, recentLimit and minFreeBytes")
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(source.rglob("*")):
            if not path.is_file():
                continue
            data = path.read_bytes()
            if path.name == "manifest.json":
                manifest = json.loads(data)
                if settings["update_url"]:
                    manifest["applications"]["zotero"]["update_url"] = settings["update_url"]
                data = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
            elif path.name == "bootstrap.js":
                marker = 'const DEFAULT_BACKEND = "";'
                text = data.decode()
                if text.count(marker) != 1:
                    raise ValueError("Expected one backend build parameter")
                data = text.replace(marker, "const DEFAULT_BACKEND = " + json.dumps(settings["default_backend"]) + ";").encode()
                marker = "const DEFAULT_PREFETCH = null;"
                if data.decode().count(marker) != 1:
                    raise ValueError("Expected one prefetch build parameter")
                data = data.replace(marker.encode(), ("const DEFAULT_PREFETCH = " + json.dumps(settings.get("prefetch")) + ";").encode())
            info = zipfile.ZipInfo(path.relative_to(source).as_posix(), (1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            archive.writestr(info, data)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--deployment-config", type=Path)
    args = parser.parse_args()
    build(args.output, args.deployment_config)
