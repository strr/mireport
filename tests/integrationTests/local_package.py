"""Tiny DTSs written to disk, packaged so Arelle can reach them offline.

An entry point has to be an absolute URI, so the files are put in a taxonomy
package whose catalog maps BASE/ onto them, as test_default_namespace_prefix
does for its schemas.
"""

import zipfile
from pathlib import Path

BASE = "https://example.com/mireport-tests"

PACKAGE_METADATA = f"""<?xml version="1.0" encoding="UTF-8"?>
<tp:taxonomyPackage xmlns:tp="http://xbrl.org/2016/taxonomy-package" xml:lang="en">
  <tp:identifier>{BASE}</tp:identifier>
  <tp:name>Local test taxonomy</tp:name>
</tp:taxonomyPackage>
"""

CATALOG = f"""<?xml version="1.0" encoding="UTF-8"?>
<catalog xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog">
  <rewriteURI uriStartString="{BASE}/" rewritePrefix="../"/>
</catalog>
"""


def packagedEntryPoint(entry: Path) -> tuple[str, Path]:
    """The URL of `entry`, and a taxonomy package of every schema and linkbase
    beside it that makes that URL (and its relative references) resolve."""
    zipPath = entry.parent / "package.zip"
    with zipfile.ZipFile(zipPath, "w") as zf:
        zf.writestr("pkg/META-INF/taxonomyPackage.xml", PACKAGE_METADATA)
        zf.writestr("pkg/META-INF/catalog.xml", CATALOG)
        for path in sorted(entry.parent.iterdir()):
            if path.suffix in {".xsd", ".xml"}:
                zf.write(path, f"pkg/{path.name}")
    return f"{BASE}/{entry.name}", zipPath
