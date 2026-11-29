"""Verify the Source worker identity while the product is public."""
import json
import re
from urllib.parse import quote
from pathlib import Path
import sys

# Isolated Python excludes the script directory. Add only the pinned controller's directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from public_product_api import MetadataReadError, fetch

REPO_ID=1343796337


def require(ok):
    if not ok:
        raise ValueError("source_request_refused")


def sha(x):
    require(type(x) is str and re.fullmatch(r"[0-9a-f]{40}",x) and x!="0"*40)
    return x


def ident(x):
    require(type(x) is int and 0<x<2**63)
    return x


def check(operator, message, read=fetch):
    """Require trusted dispatch actor guard in the workflow, then prove public source."""
    keys={"schema","source_run","source_attempt","artifact_id","artifact_digest","head","base","execution","pr","route"}
    require(type(message) is dict and set(message)==keys and message["route"]=="source" and
            type(message["schema"]) is int and message["schema"]==1)
    number=ident(message["source_run"])
    attempt=ident(message["source_attempt"])
    aid=ident(message["artifact_id"])
    head,execution=sha(message["head"]),sha(message["execution"])
    digest=message["artifact_digest"]
    require(type(digest) is str and re.fullmatch(r"sha256:[0-9a-f]{64}",digest))
    repo=read("")
    require(repo.get("id")==REPO_ID and repo.get("private") is False)  # separate private relay needed
    run=read(f"/actions/runs/{number}")
    require(run.get("id")==number and run.get("run_attempt")==attempt and
            run.get("workflow_id")==ident(operator["origin_workflow_id"]) and run.get("path")==operator["origin_path"] and
            run.get("repository",{}).get("id")==REPO_ID and run.get("head_repository",{}).get("id")==REPO_ID and
            run.get("head_sha")==head and run.get("status")=="completed" and run.get("conclusion")=="success")
    art=read(f"/actions/artifacts/{aid}")
    identity=art["workflow_run"]
    require(art.get("id")==aid and art.get("expired") is False and art.get("name")==f"ci-request-{number}-{attempt}" and
            art.get("digest")==digest and type(art.get("size_in_bytes")) is int and 0<art["size_in_bytes"]<=32768 and
            identity.get("id")==number and identity.get("head_sha")==head and
            identity.get("repository_id")==REPO_ID and identity.get("head_repository_id")==REPO_ID)
    def ref(path):
        return read("/git/ref/"+quote(path,safe="/"))["object"]["sha"]
    event=run.get("event")
    if event=="pull_request":
        pr=ident(message["pr"]); base=sha(message["base"])
        link=run["pull_requests"]
        require(len(link)==1 and link[0].get("number")==pr and link[0]["head"]["sha"]==head and link[0]["base"]["sha"]==base)
        live=read(f"/pulls/{pr}")
        hb,bb=live["head"],live["base"]
        require(live.get("number")==pr and live.get("state")=="open" and live.get("mergeable") is True and
                live.get("merge_commit_sha")==execution and hb["sha"]==head and bb["sha"]==base and
                hb["repo"]["id"]==bb["repo"]["id"]==REPO_ID and hb["ref"] in operator["trusted_pr_heads"] and
                bb["ref"] in operator["trusted_pr_bases"] and run["head_branch"]==hb["ref"])
        require(ref(f"heads/{hb['ref']}")==head and ref(f"heads/{bb['ref']}")==base and
                ref(f"pull/{pr}/merge")==execution)
        commit=read(f"/git/commits/{execution}")
        require(commit.get("sha")==execution and [p["sha"] for p in commit["parents"]]==[base,head])
    else:
        require(event in ("push","workflow_dispatch") and message["base"] is message["pr"] is None and head==execution)
        allowed=operator["trusted_push_branches"] if event=="push" else operator["trusted_manual_branches"]
        require(run["head_branch"] in allowed and ref("heads/"+run["head_branch"])==head)
    path=operator["origin_path"]
    require(re.fullmatch(r"\.github/workflows/[a-z0-9-]+\.yml",path))
    blob=read(f"/contents/{path}?ref={execution}")
    require(blob.get("sha")==sha(operator["approved_emitter_blob"]) and blob.get("type")=="file")
    return execution


def main():
    import os
    try:
        raw=os.environ.get("WORKER_REQUEST","").encode("ascii")
        require(0<len(raw)<=4096)
        def decode_unique(pairs):
            obj={}
            for k,v in pairs:
                require(k not in obj)
                obj[k]=v
            return obj
        with open("controller/.github/ci-cutover/source-public-policy.json","rb") as handle:
            policy=json.load(handle,object_pairs_hook=decode_unique)
        require(policy.get("enabled") is True)  # no fallback or variable loosening
        execution=check(policy,json.loads(raw,object_pairs_hook=decode_unique))
        with open(os.environ["GITHUB_OUTPUT"],"a",encoding="ascii") as out:
            out.write(f"execution_sha={execution}\n")
    except MetadataReadError as exc:
        raise SystemExit(f"public_metadata_refused={exc}") from None
    except Exception:
        raise SystemExit("source_public_ingress=refused") from None


if __name__=="__main__":
    main()
