from __future__ import annotations

import logging
import threading
import zipfile
from importlib.metadata import PackageNotFoundError, metadata, version
from io import BytesIO
from pathlib import Path, PurePath
from time import perf_counter_ns
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from typing import BinaryIO

from arelle import PackageManager, PluginManager
from arelle.api.Session import Session
from arelle.CntlrCmdLine import RuntimeOptions

from mireport.arelle.capabilities import (
    ArelleCapability,
    default_plugin_directory,
    detect_capabilities,
    plugins_for,
)
from mireport.arelle.support import (
    ArelleProcessingResult,
    ArelleRelatedException,
    ArelleVersionHolder,
)
from mireport.arelle.taxonomy_info_run import FROM_REPORT, TaxonomyInfoRunRegistry
from mireport.filesupport import FilelikeAndFileName
from mireport.report.reportpackage import buildReportPackage
from mireport.version import VersionInformationTuple

BIG_ARELLE_LOCK = threading.Lock()

L = logging.getLogger(__name__)

# Arelle splits its --plugins option on "|" (see CntlrCmdLine.run()).
PLUGIN_SEPARATOR = "|"
# Our packages put the report in a subdirectory of "reports/" whenever it has
# document set members (see mireport.report.reportpackage), and Arelle refuses to
# load a multi-file report entry without this plug-in: "Loading error. Inline
# document set encountered. Enable 'InlineXbrlDocumentSet' plug-in". It is inert
# for a single-document report, so any run that may load Inline XBRL enables it.
INLINE_DOCUMENT_SET_PLUGIN = "inlineXbrlDocumentSet"


def _singleFileFromResponseZip(stream: BytesIO, what: str) -> bytes:
    """Return the content of the single file Arelle wrote to its response
    zip, raising if the zip does not contain exactly one file.

    A run that loaded several Inline XBRL targets writes the file once per target,
    under the same name, the report's own (Arelle's primary model) first; that one
    is returned."""
    stream.seek(0)
    with zipfile.ZipFile(stream, "r") as zf:
        entries = zf.infolist()
        if not entries or len({e.filename for e in entries}) != 1:
            raise ArelleRelatedException(
                f"{what} has gone wrong. Zip contents: {zf.namelist()}"
            )
        return zf.read(entries[0])


def _filesFromResponseZip(stream: BytesIO, what: str) -> list[FilelikeAndFileName]:
    """Return every file Arelle wrote to its response zip, in zip order.

    Order matters and is not incidental: for an Inline XBRL document set the
    viewer plug-in writes one file per member, ordered as the documents were
    specified, and injects the viewer script and taxonomy data into the first
    one only (iXBRLViewer.py:657). The rest are plain member documents that the
    first navigates to, by the filenames recorded here.
    """
    stream.seek(0)
    with zipfile.ZipFile(stream, "r") as zf:
        entries = zf.infolist()
        if not entries:
            raise ArelleRelatedException(f"{what} has gone wrong. Zip was empty.")
        return [
            FilelikeAndFileName(fileContent=zf.read(entry), filename=entry.filename)
            for entry in entries
        ]


def _determineViewerUrl() -> str:
    try:
        viewer_version = version("ixbrl-viewer")
    except PackageNotFoundError:
        viewer_version = "1.4.60"
    return f"https://cdn.jsdelivr.net/npm/ixbrl-viewer@{viewer_version}/iXBRLViewerPlugin/viewer/dist/ixbrlviewer.js"


def _makeVersionInformation(distribution: str) -> VersionInformationTuple:
    try:
        meta = metadata(distribution)
        name = meta["Name"]
        distVersion = meta["Version"]
        if name and distVersion:
            return VersionInformationTuple(name=name, version=distVersion)
    except Exception as e:
        L.exception(f"Failed to read metadata for {distribution}", exc_info=e)
    return VersionInformationTuple(distribution, "<unknown>")


def _determineVersionInformation() -> ArelleVersionHolder:
    return ArelleVersionHolder(
        arelle=_makeVersionInformation("arelle-release"),
        ixbrlViewer=_makeVersionInformation("ixbrl-viewer"),
    )


ARELLE_VERSION_INFORMATION = _determineVersionInformation()
ARELLE_VIEWER_URL = _determineViewerUrl()


class ArelleReportProcessor:
    """Wrapper around the Arelle Session() API for the various validations and plugins wanted."""

    def __init__(
        self,
        *,
        taxonomyPackages: list[Path] | None = None,
        workOffline: bool = True,
        cacheDirectory: Path | None = None,
        pluginDirectory: Path | None = None,
        capabilities: Iterable[ArelleCapability] | None = None,
    ):
        """`capabilities` names what every report needs from Arelle; left as None,
        each report's own content decides (see `detect_capabilities`). Plug-ins that
        Arelle does not bundle are found under `pluginDirectory`, by default the
        directory named by MIREPORT_ARELLE_PLUGINS."""
        self.workOffline = bool(workOffline)
        self.cacheDirectory = cacheDirectory
        self.pluginDirectory = pluginDirectory
        self.capabilities: frozenset[ArelleCapability] | None = (
            None if capabilities is None else frozenset(capabilities)
        )
        self.taxonomyPackages: list[Path] = []
        if taxonomyPackages is not None:
            self.taxonomyPackages.extend(taxonomyPackages)

    def _plugins(self, source: FilelikeAndFileName, *always: str) -> list[str]:
        """The plug-ins a run needs: `always`, then those for the report's
        capabilities, each once."""
        capabilities = (
            detect_capabilities(source)
            if self.capabilities is None
            else self.capabilities
        )
        directory = self.pluginDirectory or default_plugin_directory()
        return list(dict.fromkeys([*always, *plugins_for(capabilities, directory)]))

    def _run(
        self,
        reportPackage: FilelikeAndFileName | None,
        options: RuntimeOptions,
        responseZipStream: BinaryIO | None = None,
    ) -> ArelleProcessingResult:
        """Run Arelle on ``reportPackage``, or with none, on the file ``options.entrypointFile``
        names."""
        ###############################
        #  Arelle is _NOT_ thread safe.
        ###############################
        #
        # If you get rid of this lock then everyone will get each other's
        # results and files, as well as or instead of their own.
        #
        # Example AssertionError: xBRL JSON has gone wrong.['foo.json',
        # 'xbrlviewer.html', 'ixbrlviewer.js']
        #
        # One person's xBRL-JSON has ended up in the same output zip as an XBRL
        # viewer.
        #
        # Example AttributeError [Exception] Failed to complete request:
        # 'RuntimeOptions' object has no attribute 'useStubViewer' [' File
        # "C:\\Users\\stuar\\Documents\\efrag\\vsme-converter\\.venv\\Lib\\site-packages\\arelle\\CntlrCmdLine.py",
        # line 1250, in run\n pluginXbrlMethod(self, options, modelXbrl,
        # _entrypoint, sourceZipStream=sourceZipStream,
        # responseZipStream=responseZipStream)\n', ' File
        # "C:\\Users\\stuar\\Documents\\efrag\\vsme-converter\\.venv\\Lib\\site-packages\\iXBRLViewerPlugin\\__init__.py",
        # line 299, in commandLineRun\n iXBRLViewerCommandLineXbrlRun(cntlr,
        # options, modelXbrl, *args, **kwargs)\n', ' File
        # "C:\\Users\\stuar\\Documents\\efrag\\vsme-converter\\.venv\\Lib\\site-packages\\iXBRLViewerPlugin\\__init__.py",
        # line 226, in iXBRLViewerCommandLineXbrlRun\n pd.builder =
        # IXBRLViewerBuilder(cntlr, useStubViewer = options.useStubViewer,
        # features=getFeaturesFromOptions(options))\n ^^^^^^^^^^^^^^^^^^^^^\n']
        #
        #
        # So we use the BIG_ARELLE_LOCK to make sure we only call in to Arelle
        # one thread at time, thus making it safe.
        #
        with BIG_ARELLE_LOCK:
            try:
                try:
                    # These survive between calls to Session() so you end up
                    # with plugins activated when you didn't specify them, like
                    # the viewer plugin appearing in validateReportPackage()
                    # output. So hard reset them while protected by the
                    # BIG_ARELLE_LOCK. close() seems to do stuff that reset()
                    # forgot about.
                    PackageManager.reset()
                    PackageManager.close()
                    PluginManager.reset()
                    PluginManager.close()
                except Exception:
                    L.exception("Failed to reset Arelle package and plugin managers")
                started = perf_counter_ns()
                if reportPackage is None:
                    with Session() as session:
                        session.run(
                            options,
                            responseZipStream=responseZipStream,
                            logFilters=[],
                        )
                        result = ArelleProcessingResult.fromSession(session)
                else:
                    with (
                        Session() as session,
                        reportPackage.fileLike() as requestZipStream,
                    ):
                        session.run(
                            options,
                            sourceZipStream=requestZipStream,
                            responseZipStream=responseZipStream,
                            logFilters=[],
                        )
                        result = ArelleProcessingResult.fromSession(session)
                    assert requestZipStream.closed, "Forgot to close the stream."
                result.elapsedNs = perf_counter_ns() - started
                return result
            except Exception as arelle_exception:
                message = "Exception encountered while calling Arelle for report."
                L.exception(message, exc_info=arelle_exception)
                raise ArelleRelatedException(message) from arelle_exception

    def _makeOptions(
        self,
        *,
        calcs: str = "c11r",
        formulaAction: str | None = None,
        abortOnMajorError: bool | None = None,
        plugins: Sequence[str] = (),
        pluginOptions: dict | None = None,
    ) -> RuntimeOptions:
        """RuntimeOptions shared by all report processing: validation on
        (calcs 1.1 round-to-nearest unless overridden, UTR, inconsistent
        duplicate facts warned) and logging to buffer. `plugins` are exactly
        those the run needs: each caller says whether that includes
        INLINE_DOCUMENT_SET_PLUGIN."""
        return RuntimeOptions(
            internetConnectivity="offline" if self.workOffline else "online",
            cacheDirectory=str(self.cacheDirectory) if self.cacheDirectory else None,
            keepOpen=True,
            logFile="logToBuffer",
            logFormat="%(message)s",
            logPropagate=False,
            packages=[str(t) for t in self.taxonomyPackages],
            plugins=PLUGIN_SEPARATOR.join(plugins) or None,
            pluginOptions=pluginOptions if pluginOptions is not None else {},
            validate=True,
            calcs=calcs,
            formulaAction=formulaAction,
            abortOnMajorError=abortOnMajorError,
            utrValidate=True,
            validateDuplicateFacts="inconsistent",
            showOptions=False,
        )

    def validateReportPackage(
        self,
        source: FilelikeAndFileName,
        *,
        disableCalculationValidation: bool = False,
    ) -> ArelleProcessingResult:
        """Validate the report package with Arelle. It may hold Inline XBRL, so
        the document set plug-in is enabled."""
        options = self._makeOptions(
            calcs="none" if disableCalculationValidation else "c11r",
            plugins=self._plugins(source, INLINE_DOCUMENT_SET_PLUGIN),
        )
        return self._run(source, options)

    def validateFile(
        self, path: str | Path, *, taxonomyPackage: bool = False
    ) -> ArelleProcessingResult:
        """Validate a file Arelle opens itself, by path or URL, as arelleCmdLine -f does: a
        taxonomy entry point, or an xBRL-JSON, xBRL-CSV or Inline XBRL report as it stands, not
        wrapped in a report package (so no report package rules apply); with
        ``taxonomyPackage``, a taxonomy package (arelleCmdLine --taxonomyPackage)."""
        options = self._makeOptions(plugins=[INLINE_DOCUMENT_SET_PLUGIN])
        options.entrypointFile = str(path)
        options.taxonomyPackage = taxonomyPackage
        return self._run(None, options)

    def validateXbrlJson(self, document: FilelikeAndFileName) -> ArelleProcessingResult:
        """Validate an xBRL-JSON document with Arelle, which loads OIM natively: the OIM and
        xBRL-JSON rules as it loads, then the same instance validation (calculations, UTR,
        duplicates) a report package gets. It goes in as one, built in memory, and holds
        no Inline XBRL, so no plug-in is needed."""
        return self._run(packageReportDocument(document), self._makeOptions())

    def generateXbrlJson(self, source: FilelikeAndFileName) -> ArelleProcessingResult:
        """Validate the report package with Arelle and, in the same session, have it
        write the report as xBRL-JSON (result.xbrl_json). This is Arelle's JSON, for a
        report whatever produced it; ours comes from mireport.xbrljson_writer."""
        return self._generateXbrlJson(
            source,
            plugins=self._plugins(
                source, INLINE_DOCUMENT_SET_PLUGIN, "saveLoadableOIM"
            ),
            pluginOptions={"saveLoadableOIM": "report.json"},
        )

    def generateXbrlJsonWithTaxonomy(
        self, source: FilelikeAndFileName, taxonomyDataFile: Path | str
    ) -> ArelleProcessingResult:
        """The xBRL-JSON, and in the same Arelle run (so the DTS is loaded and
        validated once) the baked taxonomy JSON of the report's DTS, written to
        `taxonomyDataFile` by the taxonomy-info plugin. Its "entryPointSet" is the
        report's own taxonomy references (see FromReport)."""
        from mireport.arelle import taxonomy_info

        token = TaxonomyInfoRunRegistry.open(entryPointSet=FROM_REPORT)
        try:
            result = self._generateXbrlJson(
                source,
                plugins=self._plugins(
                    source,
                    INLINE_DOCUMENT_SET_PLUGIN,
                    "saveLoadableOIM",
                    taxonomy_info.__file__,
                ),
                pluginOptions={
                    "saveLoadableOIM": "report.json",
                    "taxonomyDataFile": str(taxonomyDataFile),
                    "runToken": token,
                    "checkBaseHygiene": False,
                },
                abortOnMajorError=True,
            )
        finally:
            run = TaxonomyInfoRunRegistry.close(token)
        result.addDiagnostics(run.diagnostics)
        return result

    def _generateXbrlJson(
        self,
        source: FilelikeAndFileName,
        *,
        plugins: Sequence[str],
        pluginOptions: dict,
        abortOnMajorError: bool | None = None,
    ) -> ArelleProcessingResult:
        jsonBytesIO = BytesIO()
        # The facts are the point here, not validation messages: formulas only
        # add time.
        options = self._makeOptions(
            formulaAction="none",
            abortOnMajorError=abortOnMajorError,
            plugins=plugins,
            pluginOptions=pluginOptions,
        )
        result = self._run(source, options, jsonBytesIO)
        try:
            json = _singleFileFromResponseZip(
                jsonBytesIO, "Arelle xBRL JSON generation"
            )
            jsonFilename = PurePath(source.filename).with_suffix(".json").name
            result._xbrlJson = FilelikeAndFileName(
                fileContent=json, filename=jsonFilename
            )
        except Exception as e:
            result.addException(e)
        return result

    def generateInlineViewer(
        self, source: FilelikeAndFileName
    ) -> ArelleProcessingResult:
        viewerBytesIO = BytesIO()
        options = self._makeOptions(
            plugins=self._plugins(source, INLINE_DOCUMENT_SET_PLUGIN, "ixbrl-viewer"),
            pluginOptions={
                "saveViewerDest": viewerBytesIO,
                "viewer_feature_review": False,
                "validationMessages": True,
                "viewer_feature_highlight_facts_on_startup": False,
                "useStubViewer": False,
                "viewerNoCopyScript": True,
                "viewerURL": ARELLE_VIEWER_URL,
            },
        )
        result = self._run(source, options)
        try:
            primary, *members = _filesFromResponseZip(
                viewerBytesIO, "Arelle & inline-viewer"
            )
            viewerFilename = f"{PurePath(source.filename).stem}_viewer.html"
            result._viewer = FilelikeAndFileName(
                fileContent=primary.fileContent, filename=viewerFilename
            )
            # Renaming the primary is safe — nothing refers to it by name — but
            # the remaining document set members must keep theirs: the viewer
            # data in the primary lists them by filename and fetches them
            # relative to itself.
            result._viewerDocumentSetMembers = members
        except Exception as e:
            result.addException(
                e,
                message="Exception encountered during processing of Arelle's response stream",
            )
        return result

    @staticmethod
    def getTaxonomyPackagesFromDir(
        taxonomyPackageDir: str | Path | None,
    ) -> list[Path]:
        if taxonomyPackageDir is None:
            return []

        tdir = Path(taxonomyPackageDir)
        taxonomyPackages = [
            candidate for candidate in tdir.rglob("*.zip") if candidate.is_file()
        ]
        if not taxonomyPackages:
            raise ArelleRelatedException(
                f"Supplied {taxonomyPackageDir=} does not contain any taxonomy packages."
            )
        return taxonomyPackages


def packageReportDocument(document: FilelikeAndFileName) -> FilelikeAndFileName:
    """A single report document (Inline XBRL or xBRL-JSON) in an unconstrained report
    package of its own, the only form Arelle takes a report in here."""
    return buildReportPackage(document, topLevel=PurePath(document.filename).stem)


def getOrCreateReportPackage(reportPackage: Path) -> FilelikeAndFileName:
    """Return the given zip as-is, or wrap a single report document (Inline XBRL or
    xBRL-JSON) in an unconstrained report package."""
    if not isinstance(reportPackage, Path):
        raise ArelleRelatedException(
            f"Passed a report package {reportPackage=} that is not a Path"
        )

    if zipfile.is_zipfile(reportPackage):
        return FilelikeAndFileName(
            fileContent=reportPackage.read_bytes(), filename=reportPackage.name
        )
    if reportPackage.suffix in {".xhtml", ".html", ".htm", ".json"}:
        return packageReportDocument(
            FilelikeAndFileName(
                fileContent=reportPackage.read_bytes(), filename=reportPackage.name
            )
        )
    raise ArelleRelatedException(
        f"Passed a {reportPackage=} that has an unrecognised file type."
    )
