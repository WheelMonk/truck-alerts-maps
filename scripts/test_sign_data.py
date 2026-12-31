"""python3 scripts/test_sign_data.py: signs with a throwaway key and checks what the app would accept."""
import base64, contextlib, io, os, pathlib, subprocess, tempfile, unittest
import sign_data as s


def new_key():
    private = subprocess.run("openssl ecparam -name prime256v1 -genkey -noout | openssl pkcs8 -topk8 -nocrypt -outform DER",
                             shell=True, capture_output=True, check=True).stdout
    public = subprocess.run(["openssl", "pkey", "-inform", "DER", "-pubout", "-outform", "DER"], input=private,
                            capture_output=True, check=True).stdout
    return base64.b64encode(private).decode(), base64.b64encode(public).decode()


class SignDataTest(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        s.PUBLIC_KEYS = self.dir / "data-public-keys.txt"
        self.private, self.public = new_key()
        self.file = self.dir / "fuel-prices.json"
        self.file.write_text("{}")
        os.environ.pop("DATA_SIGNING_KEY", None)

    def sign(self, tag="fuel-prices"):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            s.sign_file(tag, str(self.file), str(self.dir))
        return out.getvalue().strip()

    def test_a_signature_fits_only_its_own_file(self):
        os.environ["DATA_SIGNING_KEY"] = self.private + "\n"
        s.PUBLIC_KEYS.write_text(f"# comment\n{new_key()[1]},{self.public}\n")
        line = pathlib.Path(self.sign()).read_text()
        sha = "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
        keys = s.public_keys()
        self.assertEqual(2, len(keys))
        self.assertTrue(s.genuine("fuel-prices", "fuel-prices.json", sha, line, keys))
        self.assertFalse(s.genuine("fuel-prices", "other.json", sha, line, keys))
        self.assertFalse(s.genuine("fuel-prices", "fuel-prices.json", "0" * 64, line, keys))
        self.assertFalse(s.genuine("fuel-prices", "fuel-prices.json", sha, line, keys[:1]))
        self.assertFalse(s.genuine("fuel-prices", "fuel-prices.json", sha, "not a signature", keys))

    def test_only_a_states_file_list_is_signed(self):
        self.assertTrue(s.needs_signature("pack-new-york", "new-york.json"))
        self.assertFalse(s.needs_signature("pack-new-york", "new-york-map.pmtiles"))
        self.assertTrue(s.needs_signature("terrain", "texas-terrain.pmtiles"))
        self.assertFalse(s.needs_signature("terrain", "texas-terrain.pmtiles.sig"))

    def test_without_a_key_it_only_warns_until_the_app_checks(self):
        self.assertEqual("", self.sign())
        s.PUBLIC_KEYS.write_text(self.public)
        with self.assertRaises(SystemExit):
            self.sign()

    def test_the_wrong_key_is_noticed(self):
        os.environ["DATA_SIGNING_KEY"] = new_key()[0]
        s.PUBLIC_KEYS.write_text(self.public)
        with self.assertRaises(SystemExit):
            self.sign()


if __name__ == "__main__":
    unittest.main()
