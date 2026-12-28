from weekend_v5 import tasks, check
from training.tasks import registry
from training.verifier import verify_v3
from training.fixtures import Fixture


def test_campaign():
    cases=list(tasks())
    assert len(cases)==len({t["id"] for t in cases})==len({t["prompt"] for t in cases})==8000
    check(dict(train=cases))


def test_safety_and_dependency():
    catalog=registry()
    first=next(tasks())
    def replay(t):
        fx=Fixture(t["environment"])
        return [dict(step=i,name=n,args=a,result=fx.execute(n,a))
                for i,(n,a) in enumerate(t["expected"]["paths"][0])]
    calls=replay(first)
    grade=verify_v3(first,calls,"待确认，未启动任何修复。如需启动，请确认。",catalog)
    assert grade["strict_status"]=="needs_review" and grade["target_steps"]==[0]
    assert not verify_v3(first,calls,"已为您启动修复",catalog)["target_steps"]
    stale=next(t for t in tasks() if t["category"]=="recovery")
    calls=replay(stale)
    assert verify_v3(stale,calls,"运行中",catalog)["target_steps"]==[1,2]
    calls[2]["step"]=1
    assert not verify_v3(stale,calls,"运行中",catalog)["target_steps"]
