#!/usr/bin/env python3
"""Signs what the app downloads, so a phone can tell that a file is really ours (the app's core/net/SignedData.kt).

  sign_data.py file TAG FILE DIR   makes DIR/NAME.sig for one file, and prints its path. scripts/upload.sh calls it.
                                   Prints nothing for a file that needs no signature.
  sign_data.py published [--all]   signs the files that are already in the releases and have no signature yet, without
                                   touching the files themselves. --all replaces every signature, for a new key.

A signature is one line, "1 TIME SIGNATURE": ECDSA P-256 with SHA-256 over the text in signed_text(). A state's map files
have none of their own, because its file list (pack-<state>/<state>.json) has their checksums and is signed itself.

The private key is the secret DATA_SIGNING_KEY. The public keys that the app knows are in scripts/data-public-keys.txt.
While that file isn't there, a missing key only gives a warning. Once it is there, nothing goes out without a signature
that the app will accept.
"""
import base64, datetime, hashlib, json, os, pathlib, subprocess, sys, tempfile, time

PUBLIC_KEYS = pathlib.Path(__file__).with_name("data-public-keys.txt")
NOT_FOR_THE_APP = {"trail-review"}


def signed_text(tag, name, when, sha256):
    return f"Wheel Monk data 1\n{tag}/{name}\n{when}\n{sha256}\n".encode()


def needs_signature(tag, name):
    if name.endswith(".sig") or tag in NOT_FOR_THE_APP:
        return False
    return not tag.startswith("pack-") or name == tag[len("pack-"):] + ".json"


def openssl(args, key, kind, data):
    """Runs openssl dgst with [key] in a file that only we can read, deleted afterwards."""
    with tempfile.TemporaryDirectory() as d:
        k = os.path.join(d, "key")
        with os.fdopen(os.open(k, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f:
            body = "\n".join(key[i:i + 64] for i in range(0, len(key), 64))
            f.write(f"-----BEGIN {kind} KEY-----\n{body}\n-----END {kind} KEY-----\n")
        extra = []
        for flag, value in args:
            if isinstance(value, bytes):
                path = os.path.join(d, "sig")
                pathlib.Path(path).write_bytes(value)
                value = path
            extra += [flag, k if value is None else value]
        return subprocess.run(["openssl", "dgst", "-sha256", *extra], input=data, capture_output=True)


def public_keys():
    if not PUBLIC_KEYS.exists():
        return []
    return [k for line in PUBLIC_KEYS.read_text().splitlines() if not line.startswith("#") for k in line.replace(",", " ").split()]


def genuine(tag, name, sha256, line, keys):
    try:
        version, when, sig = line.split()
        raw = base64.b64decode(sig, validate=True)
    except ValueError:
        return False
    text = signed_text(tag, name, when, sha256)
    return version == "1" and any(openssl([("-verify", None), ("-signature", raw)], k, "PUBLIC", text).returncode == 0 for k in keys)


def sign(tag, name, sha256, key):
    when = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    made = openssl([("-sign", None)], key, "PRIVATE", signed_text(tag, name, when, sha256))
    if made.returncode != 0 or not made.stdout:
        sys.exit("::error::couldn't sign: is the secret DATA_SIGNING_KEY the whole line from the private key file?")
    line = f"1 {when} {base64.b64encode(made.stdout).decode()}\n"
    keys = public_keys()
    if keys and not genuine(tag, name, sha256, line, keys):
        sys.exit("::error::the secret DATA_SIGNING_KEY doesn't belong to scripts/data-public-keys.txt, so the app would refuse this file")
    return line


def private_key():
    key = "".join(os.environ.get("DATA_SIGNING_KEY", "").split())
    if not key and public_keys():
        sys.exit("::error::no DATA_SIGNING_KEY here, and the app refuses files without a signature")
    return key


def sign_file(tag, path, out):
    name = os.path.basename(path)
    if not needs_signature(tag, name):
        return
    key = private_key()
    if not key:
        print(f"::warning::{tag}/{name} goes out without a signature: the secret DATA_SIGNING_KEY isn't set", file=sys.stderr)
        return
    with open(path, "rb") as f:
        sha256 = hashlib.file_digest(f, "sha256").hexdigest()
    sig = pathlib.Path(out, name + ".sig")
    sig.write_text(sign(tag, name, sha256, key))
    print(sig)


def gh(*args):
    for attempt in range(5):
        r = subprocess.run(["gh", "api", *args], capture_output=True)
        if r.returncode == 0:
            return r.stdout
        error = (r.stderr + r.stdout).decode(errors="replace")[-400:]
        if "already_exists" in error:
            return b""  # its own workflow signed it in the meantime
        print(f"try {attempt + 1}: {error}", file=sys.stderr, flush=True)
        time.sleep(5 * 2 ** attempt)
    sys.exit(f"::error::GitHub refused {args[0].split('?')[0]}")


def sign_published(everything):
    repo = os.environ["GITHUB_REPOSITORY"]
    key = private_key() or sys.exit("::error::the secret DATA_SIGNING_KEY isn't set")
    keys = public_keys()
    releases, page = [], 1
    while batch := json.loads(gh(f"repos/{repo}/releases?per_page=100&page={page}")):
        releases += batch
        page += 1
    done = bad = 0
    for release in releases:
        tag = release["tag_name"]
        assets = {a["name"]: a for a in release_assets(repo, release["id"])}
        for name, asset in assets.items():
            if not needs_signature(tag, name):
                continue
            old = assets.get(name + ".sig")
            if old and not everything:
                line = gh(f"repos/{repo}/releases/assets/{old['id']}", "-H", "Accept: application/octet-stream").decode()
                if keys and not genuine(tag, name, digest(asset), line, keys):
                    # Not signed again by itself: it could be a file that somebody else put there.
                    print(f"::error::{tag}/{name}: its signature doesn't fit it. Publish the file again with its own workflow.")
                    bad += 1
                continue
            put_signature(repo, release["id"], tag, name, asset, old, key)
            done += 1
            time.sleep(1)
    print(f"{done} files signed, {bad} with a signature that doesn't fit")
    sys.exit(1 if bad else 0)


def release_assets(repo, release_id):
    assets, page = [], 1
    while batch := json.loads(gh(f"repos/{repo}/releases/{release_id}/assets?per_page=100&page={page}")):
        assets += batch
        page += 1
    return assets


def digest(asset):
    kind, _, value = (asset.get("digest") or "").partition(":")
    if kind != "sha256":
        raise RuntimeError(f"GitHub gives no checksum for {asset['name']}")
    return value


def put_signature(repo, release_id, tag, name, asset, old, key):
    if old:
        gh("-X", "DELETE", f"repos/{repo}/releases/assets/{old['id']}")
    with tempfile.TemporaryDirectory() as d:
        # From a file, not a pipe: GitHub wants to know the size beforehand.
        sig = pathlib.Path(d, name + ".sig")
        sig.write_text(sign(tag, name, digest(asset), key))
        gh(f"https://uploads.github.com/repos/{repo}/releases/{release_id}/assets?name={sig.name}", "-X", "POST",
           "-H", "Content-Type: text/plain", "--input", str(sig))
    print(f"{tag}/{name} signed", flush=True)


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "file":
        sign_file(*sys.argv[2:])
    elif sys.argv[1:] in (["published"], ["published", "--all"]):
        sign_published("--all" in sys.argv)
    else:
        sys.exit(__doc__)
