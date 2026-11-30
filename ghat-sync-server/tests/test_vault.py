import base64, hashlib, io, json, pathlib, tempfile, threading, unittest
from concurrent.futures import ThreadPoolExecutor
from vault_app import VaultApplication, VaultStore, MAX_BYTES

class VaultTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = pathlib.Path(self.temp.name)
        self.raw_auth = b"test-user:unit-test-only-transport-password"
        self.auth = "Basic " + base64.b64encode(self.raw_auth).decode()
        self.verifier = hashlib.sha256(self.raw_auth).hexdigest()
        self.store = VaultStore(self.folder)
        self.app = VaultApplication(self.store, self.verifier)
        self.first = b"GHATBKP2" + bytes(range(128))
    def tearDown(self): self.temp.cleanup()
    def request(self, method="GET", path="/vault", body=None, auth=True, app=None, **headers):
        env = {"REQUEST_METHOD":method,"PATH_INFO":path,"wsgi.input":io.BytesIO(body or b"")}
        if body is not None: env["CONTENT_LENGTH"] = str(len(body))
        if auth: env["HTTP_AUTHORIZATION"] = self.auth
        env.update(headers); response = {}
        def start(status, values): response.update(status=int(status.split()[0]), headers=dict(values), raw_headers=values)
        response["body"] = b"".join((app or self.app)(env, start)); return response
    def create(self): return self.request("PUT", body=self.first, HTTP_IF_NONE_MATCH="*")
    def test_health_is_data_free(self):
        r=self.request(path="/healthz",auth=False);self.assertEqual(r["status"],200)
        self.assertEqual(json.loads(r["body"])["protocol"],1)
        self.assertNotIn(b"test-user",r["body"])
        self.assertEqual(sum(k.lower()=="content-type" for k,v in r["raw_headers"]),1)
    def test_requires_authentication(self): self.assertEqual(self.request(auth=False)["status"],401)
    def test_wrong_and_malformed_authentication(self):
        for header in ("Basic broken!", "Bearer abc", "Basic "+base64.b64encode(b"test-user:incorrect").decode()):
            self.assertEqual(self.request(HTTP_AUTHORIZATION=header)["status"],401)
    def test_zero_verifier_disables_enrollment(self):
        app=VaultApplication(self.store,"0"*64);self.assertEqual(self.request(app=app)["status"],401)
    def test_fails_closed_without_config(self):
        with self.assertRaises(ValueError): VaultApplication(self.store,"")
    def test_missing_vault(self): self.assertEqual(self.request()["status"],404)
    def test_first_write_requires_explicit_condition(self): self.assertEqual(self.request("PUT",body=self.first)["status"],428)
    def test_create_round_trip_and_headers(self):
        r=self.create();self.assertEqual(r["status"],200);tag=r["headers"]["ETag"]
        read=self.request();self.assertEqual(read["body"],self.first);self.assertEqual(read["headers"]["ETag"],tag)
        self.assertEqual(read["headers"]["X-Ghat-Vault"],"1");self.assertEqual(read["headers"]["Cache-Control"],"no-store")
    def test_conditional_read(self):
        tag=self.create()["headers"]["ETag"];r=self.request(HTTP_IF_NONE_MATCH=tag)
        self.assertEqual(r["status"],304);self.assertEqual(r["body"],b"")
    def test_duplicate_create_refused(self): self.create();self.assertEqual(self.create()["status"],412)
    def test_stale_update_refused(self):
        self.create();self.assertEqual(self.request("PUT",body=self.first,HTTP_IF_MATCH='"stale"')["status"],412)
        self.assertEqual(self.request()["body"],self.first)
    def test_update_and_history(self):
        tag=self.create()["headers"]["ETag"];new=self.first+b"new"
        self.assertEqual(self.request("PUT",body=new,HTTP_IF_MATCH=tag)["status"],200)
        self.assertEqual(self.request()["body"],new)
        self.assertEqual(next(self.store.history.iterdir()).read_bytes(),self.first)
    def test_interrupted_upload_does_not_replace(self):
        tag=self.create()["headers"]["ETag"]
        self.assertEqual(self.request("PUT",body=self.first,HTTP_IF_MATCH=tag,CONTENT_LENGTH="999")["status"],400)
        self.assertEqual(self.request()["body"],self.first)
        self.assertEqual(list(self.folder.glob(".incoming-*")),[])
    def test_invalid_magic_does_not_create_file(self):
        self.assertEqual(self.request("PUT",body=b"plaintext"*20,HTTP_IF_NONE_MATCH="*")["status"],400)
        self.assertFalse(self.store.current.exists())
    def test_size_limit_without_reading_body(self):
        self.assertEqual(self.request("PUT",body=self.first,CONTENT_LENGTH=str(MAX_BYTES+1),HTTP_IF_NONE_MATCH="*")["status"],413)
    def test_persistence_across_application_restart(self):
        tag=self.create()["headers"]["ETag"];restarted=VaultApplication(VaultStore(self.folder),self.verifier)
        r=self.request(app=restarted);self.assertEqual(r["body"],self.first);self.assertEqual(r["headers"]["ETag"],tag)
    def test_history_bounded(self):
        tag=self.create()["headers"]["ETag"]
        for i in range(8):tag=self.request("PUT",body=self.first+str(i).encode(),HTTP_IF_MATCH=tag)["headers"]["ETag"]
        self.assertEqual(len(list(self.store.history.glob("*.ghatbackup"))),4)
    def test_concurrent_updates_only_one_succeeds(self):
        tag=self.create()["headers"]["ETag"];barrier=threading.Barrier(2)
        def update(i):barrier.wait();return self.request("PUT",body=self.first+bytes([i]),HTTP_IF_MATCH=tag)["status"]
        with ThreadPoolExecutor(2) as pool:codes=list(pool.map(update,[1,2]))
        self.assertEqual(sorted(codes),[200,412])
    def test_read_handle_remains_consistent_during_replacement(self):
        tag=self.create()["headers"]["ETag"];file,old_tag,_=self.store.open_current()
        try:
            # Windows cannot replace an open file; POSIX deployment supports this path.
            import os
            if os.name=="posix":self.request("PUT",body=self.first+b"x",HTTP_IF_MATCH=tag)
            self.assertEqual(file.read(),self.first);self.assertEqual(old_tag,tag)
        finally:file.close()
    def test_no_path_traversal_or_other_methods(self):
        for path in ("/../office-vault.bin","/history","/vault/../x"):self.assertEqual(self.request(path=path)["status"],404)
        self.assertEqual(self.request("DELETE")["status"],405)
    def test_device_ids_are_opaque_and_authenticated(self):
        self.create();self.store._device_flushed=0
        self.request(HTTP_X_GHAT_DEVICE="a"*32)
        devices=json.loads(self.request(path="/devices")["body"]);self.assertIn("a"*32,devices)
        self.assertEqual(self.request(path="/devices",auth=False)["status"],401)
        self.request(HTTP_X_GHAT_DEVICE="computer name or employee name")
        self.assertEqual(len(self.store.devices),1)
        self.assertIn("a"*32,VaultStore(self.folder).devices)
    def test_authentication_rate_limit(self):
        for _ in range(60):self.assertEqual(self.request(auth=False)["status"],401)
        self.assertEqual(self.request(auth=False)["status"],429)
        self.assertEqual(self.request()["status"],404)
    def test_probe_isolated_from_office_and_bounded(self):
        probe=VaultStore(self.folder / "probe",history_count=1)
        app=VaultApplication(self.store,self.verifier,probe)
        r=self.request("PUT",path="/probe",body=self.first,app=app,HTTP_IF_NONE_MATCH="*")
        self.assertEqual(r["status"],200)
        self.assertEqual(self.request(app=app)["status"],404)
        self.assertEqual(self.request(path="/probe",app=app,auth=False)["status"],401)
        self.assertEqual(self.request("PUT",path="/probe",body=self.first,app=app,CONTENT_LENGTH=str(1024*1024+1),HTTP_IF_MATCH=r["headers"]["ETag"])["status"],413)
        restarted=VaultApplication(VaultStore(self.folder),self.verifier,VaultStore(self.folder / "probe"))
        self.assertEqual(self.request(path="/probe",app=restarted)["body"],self.first)

if __name__=="__main__":unittest.main()
