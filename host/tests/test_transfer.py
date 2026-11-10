import base64, hashlib, json, os, tempfile, unittest
from vdi_tunnel import transfer


class FakeIde:
    def __init__(self, files, plink_sha=None):
        self.files, self.calls, self.plink_sha = files, [], plink_sha

    def __call__(self, name, args):
        self.calls.append((name, args))
        if name == "hash_file":
            d = self.files[args["path"]]
            return f"size={len(d)} sha256={hashlib.sha256(d).hexdigest()}"
        if name == "read_file_raw":
            d = self.files[args["path"]]
            chunk = d[args["offset"]:args["offset"] + args["length"]]
            return json.dumps({"offset": args["offset"], "length": len(chunk),
                               "total_size": len(d), "base64": base64.b64encode(chunk).decode()})
        if name == "write_file":
            self.files[args["path"]] = base64.b64decode(args["contentBase64"])
            return "ok"
        if name == "run_command":
            return (self.plink_sha or hashlib.sha256(self.files[self.last_written()]).hexdigest()) + "  f"
        raise AssertionError(name)

    def last_written(self):
        return [a["path"] for n, a in self.calls if n == "write_file"][-1]


class FetchTests(unittest.TestCase):
    def test_chunked_roundtrip(self):
        data = bytes(range(256)) * 50
        ide = FakeIde({"C:/a.bin": data})
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "a.bin")
            text, err = transfer.fetch_file(ide, {"remote_path": "C:/a.bin", "local_path": out, "chunkBytes": 1000})
            self.assertFalse(err)
            self.assertEqual(open(out, "rb").read(), data)
            self.assertEqual(sum(1 for n, _ in ide.calls if n == "read_file_raw"), 13)

    def test_tamper_detected(self):
        data = b"x" * 100
        ide = FakeIde({"C:/a": data})
        real = ide.__call__

        def bad(name, args):
            out = real(name, args)
            if name == "read_file_raw":
                r = json.loads(out); r["base64"] = base64.b64encode(b"y" * r["length"]).decode(); return json.dumps(r)
            return out
        with tempfile.TemporaryDirectory() as d:
            text, err = transfer.fetch_file(bad, {"remote_path": "C:/a", "local_path": os.path.join(d, "a")})
            self.assertTrue(err)


class PutTests(unittest.TestCase):
    def _put(self, content, **kw):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.ksh"); open(p, "wb").write(content)
            ide = FakeIde({})
            res = transfer.put_file_to_linux(ide, {"local_path": p, "remote_path": "/ae/data/tmp/ex98803/s.ksh",
                                                    "session": "scalb08ihe", **kw})
            return ide, res

    def test_lf_normalised_and_verified(self):
        ide, (text, err) = self._put(b"\xef\xbb\xbf#!/bin/ksh\r\necho hi\r\n", mode="755")
        self.assertFalse(err)
        w = [a for n, a in ide.calls if n == "write_file"][0]
        self.assertEqual(w["path"], "L:/ae/data/tmp/ex98803/s.ksh")
        self.assertEqual(base64.b64decode(w["contentBase64"]), b"#!/bin/ksh\necho hi\n")
        cmd = [a for n, a in ide.calls if n == "run_command"][0]["args"][-1]
        self.assertIn("chmod 755", cmd)

    def test_hash_mismatch_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "f"); open(p, "wb").write(b"abc")
            ide = FakeIde({}, plink_sha="0" * 64)
            _, err = transfer.put_file_to_linux(ide, {"local_path": p, "remote_path": "/ae/data/f", "session": "s"})
            self.assertTrue(err)


if __name__ == "__main__":
    unittest.main()
