#!/usr/bin/env python3
"""Collects the ready-made voices the app offers (Settings -> Alert voice -> App voices).

They're Piper voices whose model cards list public domain recordings, taken unchanged from sherpa-onnx's
"tts-models" release. Every file is checked against the checksum the app also has built in
(core/voice/VoiceCatalog.kt in tacoma-obd), so changing a voice here means changing it there too.

  python3 scripts/build_voices.py --out voices
"""
import argparse, hashlib, pathlib, tarfile, tempfile, urllib.request

SOURCE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/tts-models/vits-piper-%s.tar.bz2"
# name: (sha256 of the .onnx, sha256 of the .onnx.json)
VOICES = {
    "en_US-kristin-medium": ("f9a5c375c70ddc33ccdb3969c76a4d7cc5255ac08119a312b0034a1d07041be6", "5681426d4aead22195de70531eeeeddb46493cfaffc5764b2ea3db73428b651c"),
    "en_US-ljspeech-medium": ("8ceba58a4b540d4e7e7e24ad079cf0d92762a4fd334e059f12940787c6c37b3d", "141d612cc0a95ed7efc1ca936b845c2364967f2e9217c5dbfcf69fc4d6c65860"),
    "en_US-norman-medium": ("fa06b6b8b280e176b17f8424e05ca12d0223eeac9a31c87230937fe7120fbe2a", "6c2db7f558a4a8deb9fe822583c1c5105f6c4e834dd0f9de8ad17a888ee9fe1d"),
    "en_US-john-medium": ("4fb0dd1c34ec1add55e71a1ea84166f798922867bd4609e0a094ce4a285f940e", "af60f177b6b550f3d7a302720c0fb89e7f94a82b5dca464775ef63b1c69ba09a"),
    "en_US-bryce-medium": ("d67d47f0ca0cb5983238b6266eaa5519ce1c57614ac29be26211455135b4c0c2", "7ceb1bc4af6d4e41b6d1edbb86c67e91e01eaa71f66db4cd0ae92ac704d415be"),
}


def collect(name, sums, out):
    wanted = {f"{name}.onnx": sums[0], f"{name}.onnx.json": sums[1], "MODEL_CARD": None}
    with tempfile.TemporaryFile() as tmp:
        with urllib.request.urlopen(SOURCE % name, timeout=120) as src:
            while chunk := src.read(1 << 20):
                tmp.write(chunk)
        tmp.seek(0)
        with tarfile.open(fileobj=tmp, mode="r:bz2") as tar:
            for m in tar:
                short = m.name.rsplit("/", 1)[-1]
                if not m.isfile() or short not in wanted:
                    continue
                data = tar.extractfile(m).read()
                expected = wanted.pop(short)
                if expected and hashlib.sha256(data).hexdigest() != expected:
                    raise SystemExit(f"{short} changed at the source, not publishing it")
                (out / (f"{name}.MODEL_CARD.txt" if short == "MODEL_CARD" else short)).write_bytes(data)
    if wanted:
        raise SystemExit(f"{name}: missing {', '.join(wanted)}")
    print(name, "ok", flush=True)


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    a.add_argument("--out", type=pathlib.Path, required=True)
    out = a.parse_args().out
    out.mkdir(parents=True, exist_ok=True)
    for name, sums in VOICES.items():
        collect(name, sums, out)
