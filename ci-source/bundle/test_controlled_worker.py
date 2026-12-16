import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import controlled_worker as worker

def canonical(x):
    return json.dumps(x,sort_keys=True,separators=(",",":"))

class Binding(unittest.TestCase):
    def sample(self,route="source"):
        name, lanes=worker.ROUTES[route]
        path=".github/workflows/"+name
        wire={"schema":1,"source_run":31,"source_attempt":1,"artifact_id":51,"artifact_digest":"sha256:"+"4"*64,
            "head":"2"*40,"execution":"2"*40,"pr":None,"base":None,"route":route}
        if route=="runtime-windows": wire.update(source_ref="2"*40,packager_ref="e0204fe6fe83b0f31818d88e4f296c70e230d172")
        if route=="web": wire["source_event"]="push"
        if route=="release-source": wire["release_ref"]="refs/tags/v1.2.3"
        tag="ci-worker-source-v1"
        key=hashlib.sha256(canonical([402,path,tag,"1"*40,271,canonical(wire)]).encode()).hexdigest()
        e=dict(WORKER_ROUTE=route,RECEIPT_KEY=key,WORKER_REQUEST=canonical(wire),GITHUB_REF_NAME=tag,
          GITHUB_REPOSITORY_ID=str(worker.REPO_ID),GITHUB_SHA="1"*40,ACTUAL_WORKFLOW_SHA="1"*40,PINNED_WORKER_SHA="1"*40,
          GITHUB_EVENT_NAME="workflow_dispatch",GITHUB_ACTOR_ID="271",BROKER_ACTOR_ID="271",GITHUB_RUN_ID="311",
          GITHUB_RUN_ATTEMPT="1",GITHUB_REF="refs/tags/"+tag,GITHUB_WORKFLOW_REF=f"{worker.PUBLIC}/{path}@refs/tags/{tag}",
          SOURCE_DELIVERY=canonical({"broker_run":191,"broker_attempt":1,"slots":{lane:{"comment":i,"commitment":str(i)*64} for i,lane in enumerate(sorted(lanes),1)}}))
        run=dict(workflow_id=402,id=311,run_attempt=1,head_sha="1"*40,head_branch=tag,path=path,actor={"id":271},
            repository={"id":worker.REPO_ID},event="workflow_dispatch",display_title="emo-ci-candidate-"+key)
        return e,run

    def test_exact_requests(self):
        for route in worker.ROUTES:
            with self.subTest(route=route):
                self.assertEqual(worker.admit(*self.sample(route)),"2"*40)

    def test_native_source_uses_same_exact_binding_without_mailbox(self):
        e, run = self.sample()
        self.assertEqual(worker.admit({**e, "SOURCE_DELIVERY": ""}, run, ssh=True), "2"*40)
        with self.assertRaises(ValueError):
            worker.admit(e, run, ssh=True)
        with self.assertRaises(ValueError):
            worker.admit({**e, "SOURCE_DELIVERY": "", "GITHUB_ACTOR_ID": "272"}, run, ssh=True)
        with self.assertRaises(ValueError):
            worker.admit({**e, "SOURCE_DELIVERY": "", "RECEIPT_KEY": "f"*64}, run, ssh=True)

    def test_source_only_upgrade_preserves_scope_and_pin(self):
        def candidate(route, tag, *, missing=None, wrong_pin=False):
            e, run = self.sample(route)
            wire = dict(schema=2, source_repository=worker.PRODUCT_ID, source_run=31, source_attempt=2,
                        source_event="pull_request", head="2"*40, base="3"*40, execution="4"*40,
                        pr=73, route=route)
            if route == "source":
                wire.update(scope_before=None, scope_ref="refs/pull/73/merge")
            if missing:
                del wire[missing]
            digest = hashlib.sha256(canonical([
                run["workflow_id"], run["path"], tag, run["head_sha"], run["actor"]["id"], canonical(wire)
            ]).encode()).hexdigest()
            run.update(head_branch=tag, display_title="emo-ci-candidate-" + digest)
            e.update(GITHUB_REF_NAME=tag, GITHUB_REF="refs/tags/" + tag, SOURCE_DELIVERY="",
                     GITHUB_WORKFLOW_REF=f"{worker.PUBLIC}/{run['path']}@refs/tags/{tag}",
                     WORKER_REQUEST=canonical(wire), RECEIPT_KEY=digest)
            if wrong_pin:
                e["PINNED_WORKER_SHA"] = "5"*40
            return worker.admit(e, run, ssh=True)

        v2, v3 = "ci-worker-public-core-v2", "ci-worker-public-source-v3"
        self.assertEqual(candidate("web", v2), "4"*40)
        for tag in (v2, v3):
            self.assertEqual(candidate("source", tag), "4"*40)
            for field in ("scope_before", "scope_ref"):
                with self.assertRaises(ValueError):
                    candidate("source", tag, missing=field)
        with self.assertRaises(ValueError):
            candidate("source", v3, wrong_pin=True)
        with self.assertRaises(ValueError):
            candidate("web", v3)
        sdk114 = worker.WEB_SDK114_TAG
        self.assertEqual(candidate("web", sdk114), "4"*40)
        with self.assertRaises(ValueError):
            candidate("web", sdk114, wrong_pin=True)
        with self.assertRaises(ValueError):
            candidate("source", sdk114)

    def test_native_display_rejects_delivery_other_routes_and_pr(self):
        e, run = self.sample("display")
        with self.assertRaises(ValueError):
            worker.admit(e, run, ssh=True)
        e["SOURCE_DELIVERY"] = ""
        self.assertEqual(worker.admit(e, run, ssh=True), "2"*40)
        wire = json.loads(e["WORKER_REQUEST"])
        wire.update(pr=73, base="5"*40)
        e["WORKER_REQUEST"] = canonical(wire)
        e["RECEIPT_KEY"] = hashlib.sha256(canonical([
            run["workflow_id"], run["path"], run["head_branch"], run["head_sha"],
            run["actor"]["id"], e["WORKER_REQUEST"],
        ]).encode()).hexdigest()
        run["display_title"] = "emo-ci-candidate-" + e["RECEIPT_KEY"]
        with self.assertRaises(ValueError):
            worker.admit(e, run, ssh=True)

    def test_native_diagnostics_keep_exact_workflow_and_reject_pr(self):
        for route in worker.DIAGNOSTIC_ROUTES:
            with self.subTest(route=route):
                e, run = self.sample(route)
                e["SOURCE_DELIVERY"] = ""
                self.assertEqual(worker.admit(e, run, ssh=True), "2" * 40)
                with self.assertRaises(ValueError):
                    worker.admit(e, {**run, "path": ".github/workflows/dispatch-display-candidate.yml"}, ssh=True)
                wire = json.loads(e["WORKER_REQUEST"])
                wire.update(pr=73, base="5" * 40)
                e["WORKER_REQUEST"] = canonical(wire)
                e["RECEIPT_KEY"] = hashlib.sha256(canonical([
                    run["workflow_id"], run["path"], run["head_branch"], run["head_sha"],
                    run["actor"]["id"], e["WORKER_REQUEST"],
                ]).encode()).hexdigest()
                run["display_title"] = "emo-ci-candidate-" + e["RECEIPT_KEY"]
                with self.assertRaises(ValueError):
                    worker.admit(e, run, ssh=True)

    def test_native_build_routes_keep_packager_selection(self):
        for route in ("windows-package", "runtime-windows", "release-source"):
            with self.subTest(route=route):
                e, run = self.sample(route)
                e["SOURCE_DELIVERY"] = ""
                if route == "runtime-windows":
                    with self.assertRaises(ValueError):
                        worker.admit(e, run, ssh=True)
                    wire = json.loads(e["WORKER_REQUEST"])
                    wire["packager_ref"] = worker.NATIVE_PACKAGER
                    e["WORKER_REQUEST"] = canonical(wire)
                    e["RECEIPT_KEY"] = hashlib.sha256(canonical([
                        run["workflow_id"], run["path"], run["head_branch"], run["head_sha"],
                        run["actor"]["id"], e["WORKER_REQUEST"],
                    ]).encode()).hexdigest()
                    run["display_title"] = "emo-ci-candidate-" + e["RECEIPT_KEY"]
                self.assertEqual(worker.admit(e, run, ssh=True), "2" * 40)

    def test_native_web_retains_event_and_request_binding(self):
        for event, pr in (("push", None), ("workflow_dispatch", None), ("pull_request", 73)):
            e, run = self.sample("web")
            with self.assertRaises(ValueError):
                worker.admit(e, run, ssh=True)
            e["SOURCE_DELIVERY"] = ""
            wire = json.loads(e["WORKER_REQUEST"])
            wire.update(source_event=event, pr=pr, base="5"*40 if pr else None)
            e["WORKER_REQUEST"] = canonical(wire)
            e["RECEIPT_KEY"] = hashlib.sha256(canonical([
                run["workflow_id"], run["path"], run["head_branch"], run["head_sha"],
                run["actor"]["id"], e["WORKER_REQUEST"],
            ]).encode()).hexdigest()
            run["display_title"] = "emo-ci-candidate-" + e["RECEIPT_KEY"]
            self.assertEqual(worker.admit(e, run, ssh=True), "2"*40)
            wire["source_event"] = "push" if pr else "pull_request"
            e["WORKER_REQUEST"] = canonical(wire)
            e["RECEIPT_KEY"] = hashlib.sha256(canonical([
                run["workflow_id"], run["path"], run["head_branch"], run["head_sha"],
                run["actor"]["id"], e["WORKER_REQUEST"],
            ]).encode()).hexdigest()
            run["display_title"] = "emo-ci-candidate-" + e["RECEIPT_KEY"]
            with self.assertRaises(ValueError):
                worker.admit(e, run, ssh=True)

    def test_reject_ambiguous_or_wrong(self):
        e,r=self.sample()
        for field in ("GITHUB_REF","RECEIPT_KEY","PINNED_WORKER_SHA","WORKER_ROUTE","BROKER_ACTOR_ID","SOURCE_DELIVERY"):
            with self.subTest(field=field),self.assertRaises((KeyError,ValueError)):
                worker.admit({**e,field:"not-valid"},r)
        for k in ("head_sha","id","run_attempt","head_branch","display_title","workflow_id"):
            with self.subTest(field=k), self.assertRaises(ValueError):
                worker.admit(e,{**r,k:"wrong"})
        d=json.loads(e["SOURCE_DELIVERY"]); d["slots"]["windows-runtime"]=d["slots"]["linux-runtime"]
        with self.assertRaises(ValueError): worker.admit({**e,"SOURCE_DELIVERY":canonical(d)},r)

    def test_runtime_rejects_even_canonical_wrong_builder_or_source(self):
        for change in ("omit","wrong-builder","wrong-sha","invalid-ref","bare-alias","main"):
            e,r=self.sample("runtime-windows")
            obj=json.loads(e["WORKER_REQUEST"])
            if change=="omit": del obj["source_ref"]; del obj["packager_ref"]
            if change=="wrong-builder": obj["packager_ref"]="refs/heads/master"
            if change=="wrong-sha": obj["source_ref"]="3"*40
            if change=="invalid-ref": obj["source_ref"]="refs/heads/../foo"
            if change=="bare-alias": obj["source_ref"]="master"
            if change=="main": obj["source_ref"]="main"
            e["WORKER_REQUEST"]=canonical(obj)
            e["RECEIPT_KEY"]=hashlib.sha256(canonical([r["workflow_id"],r["path"],r["head_branch"],r["head_sha"],r["actor"]["id"],canonical(obj)]).encode()).hexdigest()
            r["display_title"]="emo-ci-candidate-"+e["RECEIPT_KEY"]
            with self.subTest(change=change):
                if change=="main": self.assertEqual(worker.admit(e,r),obj["execution"])
                else:
                    with self.assertRaises(ValueError): worker.admit(e,r)
    def test_explicit_controlled_checkout_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            work=Path(tmp)/"product"
            work.mkdir();(work/"sample").write_text("fixture")
            worker.main("cleanup-product",{"GITHUB_WORKSPACE":tmp})
            self.assertEqual(list(Path(tmp).iterdir()),[])

    def test_cms_selects_each_recipient_by_its_certificate(self):
        from source_receive import _decrypt
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            keys=[]
            for i in range(4):
                cert,key=root/f"cert{i}",root/f"key{i}"
                subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-nodes","-days","1",
                    "-subj","/CN=controlled-source","-keyout",str(key),"-out",str(cert)],
                    stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,check=True)
                keys.append((cert,key))
            source=root/"source"; source.write_bytes(b"synthetic multi-recipient fixture")
            sealed=root/"sealed"
            subprocess.run(["openssl","cms","-encrypt","-binary","-aes-256-cbc","-outform","DER",
                "-in",str(source),"-out",str(sealed),*(str(cert) for cert,_ in keys)],check=True)
            for i,(cert,key) in enumerate(keys):
                out=root/f"plain{i}"
                _decrypt(key,sealed,out,cert)
                self.assertEqual(source.read_bytes(),out.read_bytes())

    def test_no_raw_key_after_receive(self):
        e,_=self.sample()
        with tempfile.TemporaryDirectory() as tmp:
            e.update(SOURCE_LANE="linux-runtime",RUNNER_TEMP=tmp,GITHUB_WORKSPACE=tmp,
                GITHUB_OUTPUT=str(Path(tmp)/"out"),EXECUTION_SHA="2"*40,SOURCE_MAILBOX_ISSUE="23",MAILBOX_TOKEN="only-read")
            worker.main("key",e)
            self.assertTrue((Path(tmp)/"controlled-source-recipient"/"recipient.pem").is_file())
            with patch.object(worker,"receive_from_mailbox") as recv:
                worker.main("receive",e)
            args=recv.call_args.kwargs
            self.assertEqual(args["expected"]["origin_run"],191)
            self.assertEqual(args["expected"]["worker_run"],311)
            self.assertEqual(args["expected"]["source_sha"],"2"*40)
            self.assertTrue(args["broker_redirect"])
            self.assertEqual(args["recipient_certificate"].name,"recipient.pem")
            self.assertFalse(args["private_key"].exists())
            worker.main("cleanup",e)
            self.assertFalse((Path(tmp)/"controlled-source-recipient").exists())

if __name__ == "__main__": unittest.main()

