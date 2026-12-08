import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from functools import partial
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen


CRANE_ARCHIVE = "go-containerregistry_Linux_x86_64.tar.gz"
CRANE_VERSION = "v0.22.1"
CRANE_SHA256 = "0ab7a1d6932a213aed964ce97666c3077fe691c8606413674a8b3e0b9ec4cda0"


def matches_sha256(path, expected):
    if not path.is_file():
        return False
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for data in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(data)
    return digest.hexdigest() == expected


def cache_file(path, digest, populate):
    if matches_sha256(path, digest):
        return
    print(f"Preparing {path.name}", file=sys.stderr)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        staging = Path(directory) / path.name
        populate(staging)
        if not matches_sha256(staging, digest):
            raise RuntimeError(f"SHA256 mismatch for {path.name}")
        staging.replace(path)


def download(url, destination):
    result = subprocess.run(
        [
            "curl", "--fail", "--silent", "--show-error", "--location",
            "--netrc-optional", "--retry", "2", "--connect-timeout", "15",
            "--max-time", "600", "--output", str(destination), url,
        ],
    )
    if result.returncode:
        raise RuntimeError(f"Download failed for {destination.name} (curl exit {result.returncode})")


def extract_file(archive_path, member, destination):
    with tarfile.open(archive_path) as archive:
        if not archive.getmember(member).isfile():
            raise RuntimeError(f"{member} is not a regular file in {archive_path.name}")
        with archive.extractfile(member) as source, destination.open("wb") as output:
            shutil.copyfileobj(source, output)


def crane_binary(cache_dir):
    installed = shutil.which("crane")
    if installed:
        return installed
    tools = cache_dir / "crane" / CRANE_VERSION
    binary = tools / "crane"
    if not binary.is_file():
        archive = tools / CRANE_ARCHIVE
        url = os.environ.get("PACE_SMOKE_CRANE_URL") or (
            f"https://github.com/google/go-containerregistry/releases/download/{CRANE_VERSION}/{CRANE_ARCHIVE}"
        )
        cache_file(archive, CRANE_SHA256, partial(download, url))
        with tempfile.TemporaryDirectory(dir=tools) as directory:
            staging = Path(directory) / "crane"
            extract_file(archive, "crane", staging)
            staging.chmod(0o755)
            staging.replace(binary)
    return str(binary)


def open_anonymous_blob(reference):
    image, digest = reference.rsplit("@", 1)
    registry, repository = image.split("/", 1)
    url = f"https://{registry}/v2/{repository}/blobs/{digest}"
    try:
        return urlopen(url, timeout=30)
    except HTTPError as error:
        scheme, _, challenge = error.headers.get("WWW-Authenticate", "").partition(" ")
        if error.code != 401 or scheme.lower() != "bearer":
            raise
        fields = dict(re.findall(r'(\w+)="([^"]+)"', challenge))
        realm = fields.pop("realm", "")
        if urlsplit(realm).scheme != "https":
            raise
    separator = "&" if urlsplit(realm).query else "?"
    with urlopen(f"{realm}{separator}{urlencode(fields)}", timeout=30) as response:
        reply = json.load(response)
    token = reply.get("token") or reply.get("access_token")
    if not token:
        return None
    request = Request(url)
    request.add_unredirected_header("Authorization", f"Bearer {token}")
    return urlopen(request, timeout=30)


def registry_blob(cache_dir, reference, destination):
    try:
        stream = open_anonymous_blob(reference)
    except HTTPError as error:
        if error.code not in (401, 403):
            raise
        stream = None
    if stream is not None:
        with stream, destination.open("wb") as output:
            shutil.copyfileobj(stream, output, length=1024 * 1024)
        return
    with destination.open("wb") as output:
        subprocess.run(
            [crane_binary(cache_dir), "blob", reference],
            stdout=output,
            check=True,
            timeout=600,
        )


def registry_rpm(cache_dir, reference, member, destination):
    layer = destination.with_name("layer.tar")
    registry_blob(cache_dir, reference, layer)
    extract_file(layer, member, destination)


def prepare_artifacts(cache_dir):
    repo = Path(__file__).resolve().parents[4]
    repositories = repo / "3rdparty/pace_test_runtime/repositories.bzl"
    manifest = next(
        assignment.value
        for assignment in ast.parse(repositories.read_text()).body
        if isinstance(assignment, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "PACE_TEST_ARTIFACTS"
                for target in assignment.targets)
    )
    artifacts = ast.literal_eval(manifest)
    distfiles = cache_dir / "distfiles"
    for name, (url, digest) in {**artifacts["rpms"], **artifacts["runtime_rpms"]}.items():
        filename = Path(urlsplit(url).path).name
        if not filename.endswith(".x86_64.rpm"):
            continue
        layer = artifacts["rpm_layers"].get(name)
        populate = partial(registry_rpm, cache_dir, *layer) if layer else partial(download, url)
        cache_file(distfiles / filename, digest, populate)

    digest = artifacts["manager_layers"]["x86"]
    blob_name = f"sha256:{digest}"
    reference = f"{artifacts['manager_repo']}@{blob_name}"
    cache_file(distfiles / blob_name, digest, partial(registry_blob, cache_dir, reference))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Prepare the pinned PACE Provider-offline test artifacts.")
    parser.add_argument("cache_dir", type=Path)
    prepare_artifacts(parser.parse_args().cache_dir.resolve())
