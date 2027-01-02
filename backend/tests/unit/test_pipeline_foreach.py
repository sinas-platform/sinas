"""forEach on pipeline steps (sinas#337): run a connector or function step once
per item of a list.

Covers save/apply validation, and full runs through run_pipeline with the
connector/function executors faked: input order, distinct, concurrency
limits, maxItems and output-size overflow, skip and fail, per-item retry,
the run user's credentials on every connector item, and that no item input,
output or response body reaches the pipeline_runs record.
"""
import asyncio
import contextlib
import json
import types
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models import Pipeline
from app.models.pipeline import PipelineRun
from app.services import pipeline_mapping as pm
from app.services import pipeline_runner as pr
from app.services.pipeline_validation import validate_pipeline_definition
from tests.conftest import auth_headers

# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _list_step():
    return {
        "name": "history", "type": "connector", "connector": "mail/api",
        "operation": "list-history", "input": {"maxResults": 200},
    }


def _foreach_step(**over):
    step = {
        "name": "messages", "type": "connector", "connector": "mail/api",
        "operation": "get-message",
        "forEach": {
            "items.$": "steps.history.output.body.history[].messagesAdded[].message.id",
            "maxItems": 200,
        },
        "input": {"id.$": "item", "format": "full"},
    }
    step.update(over)
    return step


def _errors(*steps, **kw):
    return validate_pipeline_definition(list(steps), **kw)


def _cfg(**over):
    return {"items.$": "steps.history.output.body.ids", "maxItems": 10, **over}


def test_valid_connector_and_function_foreach():
    assert _errors(_list_step(), _foreach_step()) == []
    fn = {
        "name": "each", "type": "function", "function": "ns/fn",
        "forEach": _cfg(concurrency=3, distinct=True, onItemError="skip"),
        "input": {"id.$": "item", "position.$": "index", "run.$": "run.id"},
    }
    assert _errors(_list_step(), fn) == []


@pytest.mark.parametrize("step", [
    {"name": "a", "type": "agent", "agent": "ns/a"},
    {"name": "q", "type": "query", "query": "ns/q"},
    {"name": "l", "type": "load", "connection": "c", "table": "t",
     "primaryKey.$": "item.id", "items.$": "steps.history.output.body"},
])
def test_foreach_only_on_connector_and_function(step):
    errors = _errors(_list_step(), {**step, "forEach": _cfg()})
    assert any("only supported on connector and function steps" in e for e in errors), errors


def test_items_and_max_items_required():
    errors = _errors(_list_step(), _foreach_step(forEach={"concurrency": 2}))
    assert any("forEach.items.$ is required" in e for e in errors)
    assert any("forEach.maxItems is required" in e for e in errors)


def test_items_must_be_valid_jmespath():
    errors = _errors(_list_step(), _foreach_step(forEach=_cfg(**{"items.$": "steps.[["})))
    assert any("invalid JMESPath" in e for e in errors), errors


def test_items_expression_cant_use_item_or_index():
    errors = _errors(_list_step(), _foreach_step(forEach=_cfg(**{"items.$": "item.ids"})))
    assert any("forEach.items.$ can't use ['item']" in e for e in errors), errors


def test_max_items_and_concurrency_caps(monkeypatch):
    monkeypatch.setattr(settings, "pipeline_foreach_max_items", 50)
    monkeypatch.setattr(settings, "pipeline_foreach_max_concurrency", 4)
    errors = _errors(_list_step(), _foreach_step(forEach=_cfg(maxItems=51, concurrency=5)))
    assert any("maxItems 51 is over the limit of 50 (PIPELINE_FOREACH_MAX_ITEMS)" in e for e in errors)
    assert any("concurrency 5 is over the limit of 4 (PIPELINE_FOREACH_MAX_CONCURRENCY)" in e for e in errors)
    assert _errors(_list_step(), _foreach_step(forEach=_cfg(maxItems=50, concurrency=4))) == []


@pytest.mark.parametrize("over, message", [
    ({"maxItems": 0}, "maxItems must be a positive integer"),
    ({"maxItems": True}, "maxItems must be a positive integer"),
    ({"concurrency": 0}, "concurrency must be a positive integer"),
    ({"distinct": "yes"}, "distinct must be true or false"),
    ({"onItemError": "ignore"}, "onItemError must be one of"),
    ({"batchSize": 5}, "unknown forEach keys: ['batchSize']"),
    ({"forEach": _cfg()}, "forEach can't be nested"),
])
def test_bad_foreach_config(over, message):
    errors = _errors(_list_step(), _foreach_step(forEach=_cfg(**over)))
    assert any(message in e for e in errors), errors


def test_foreach_must_be_an_object():
    errors = _errors(_list_step(), _foreach_step(forEach="steps.history.output"))
    assert any("forEach must be an object" in e for e in errors)


def test_flat_foreach_expression_key_gets_a_hint():
    step = _foreach_step()
    step.pop("forEach")
    step["forEach.$"] = "steps.history.output.body.ids"
    errors = _errors(_list_step(), step)
    assert any("use 'forEach: {items.$" in e for e in errors), errors


def test_foreach_step_cant_declare_cursor():
    errors = _errors(_list_step(), _foreach_step(cursor={"param": "p", "path": "body.x"}))
    assert any("can't declare cursor" in e for e in errors), errors


@pytest.mark.parametrize("step", [
    {"name": "x", "type": "connector", "connector": "ns/c", "operation": "op",
     "input": {"id.$": "item.id"}},
    {"name": "x", "type": "function", "function": "ns/f", "input.$": "{n: index}"},
    {"name": "x", "type": "agent", "agent": "ns/a", "message.$": "join(`,`, [item])"},
    {"name": "x", "type": "query", "query": "ns/q", "input": {"deep": [{"v.$": "item"}]}},
])
def test_item_and_index_only_inside_foreach(step):
    errors = _errors(_list_step(), step)
    assert any("exist only inside a forEach step" in e for e in errors), errors


@pytest.mark.parametrize("step", [
    {"name": "x", "type": "connector", "connector": "ns/c", "operation": "op",
     "cursor": {"param": "since", "path": "item.id"}},
    {"name": "x", "type": "load", "connection": "c", "table": "t",
     "primaryKey.$": "item.id", "items.$": "item"},
])
def test_cursor_path_and_load_items_cant_use_item(step):
    errors = _errors(_list_step(), step)
    assert any("exist only inside a forEach step" in e for e in errors), errors


@pytest.mark.parametrize("name", [
    "PIPELINE_FOREACH_MAX_ITEMS", "PIPELINE_FOREACH_DEFAULT_CONCURRENCY",
    "PIPELINE_FOREACH_MAX_CONCURRENCY", "PIPELINE_FOREACH_MAX_OUTPUT_BYTES",
])
def test_foreach_settings_must_be_positive(monkeypatch, name):
    from pydantic import ValidationError

    from app.core.config import Settings

    monkeypatch.setenv(name, "0")
    with pytest.raises(ValidationError, match=f"{name} must be at least 1"):
        Settings()


def test_item_names_relative_to_list_elements_are_fine():
    # `item` inside a projection or filter is a field of each element, not the
    # forEach item.
    step = {"name": "x", "type": "connector", "connector": "ns/c", "operation": "op",
            "input": {"ids.$": "steps.history.output.body[].item",
                      "hit.$": "steps.history.output.body[?item == 'a']"}}
    assert _errors(_list_step(), step) == []


def test_output_mapping_cant_use_item():
    errors = _errors(_list_step(), output_mapping={"output.$": "item"})
    assert any("output uses ['item']" in e for e in errors), errors


def test_load_primary_key_still_reads_item():
    load = {"name": "l", "type": "load", "connection": "c", "table": "t",
            "primaryKey.$": "item.id", "items.$": "steps.history.output.body"}
    assert _errors(_list_step(), load) == []


def test_root_fields():
    assert pm.root_fields("item") == {"item"}
    assert pm.root_fields("item.id") == {"item"}
    assert pm.root_fields("{a: item, b: index}") == {"item", "index"}
    assert pm.root_fields("steps.a.output[].item") == {"steps"}
    assert pm.root_fields("steps.a.output[?id == item]") == {"steps"}
    assert pm.root_fields("sort_by(steps.a, &item)") == {"steps"}
    assert pm.root_fields("steps.a | item") == {"steps"}
    assert pm.root_fields("a || index") == {"a", "index"}
    assert pm.root_fields("!item") == {"item"}


def test_pipeline_create_schema_refuses_over_cap(monkeypatch):
    from pydantic import ValidationError

    from app.schemas.pipeline import PipelineCreate

    monkeypatch.setattr(settings, "pipeline_foreach_max_items", 10)
    with pytest.raises(ValidationError, match="PIPELINE_FOREACH_MAX_ITEMS"):
        PipelineCreate(name="p", steps=[_list_step(), _foreach_step(forEach=_cfg(maxItems=11))])


def test_pipeline_spec_refuses_over_cap(monkeypatch):
    """Config apply builds a PipelineSpec; over-cap values are refused there."""
    from pydantic import ValidationError

    from app.schemas.spec.pipeline import PipelineSpec

    monkeypatch.setattr(settings, "pipeline_foreach_max_concurrency", 2)
    with pytest.raises(ValidationError, match="PIPELINE_FOREACH_MAX_CONCURRENCY"):
        PipelineSpec(name="p", steps=[_list_step(), _foreach_step(forEach=_cfg(concurrency=3))])


def _config_doc(for_each: dict) -> str:
    step = _foreach_step(forEach=for_each)
    return json.dumps({
        "apiVersion": "sinas.co/v1", "kind": "SinasConfig",
        "metadata": {"name": f"fe-{uuid.uuid4().hex[:6]}"},
        "spec": {"pipelines": [{
            "namespace": "fe", "name": f"p{uuid.uuid4().hex[:6]}",
            "steps": [_list_step(), step],
            "output.$": "length(steps.messages.output)",
        }]},
    })


async def test_config_validate_refuses_over_cap(client, admin_user):
    doc = _config_doc(_cfg(maxItems=settings.pipeline_foreach_max_items + 1))
    r = await client.post("/api/v1/config/validate", json={"config": doc}, headers=auth_headers(admin_user))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["valid"] is False
    assert any("PIPELINE_FOREACH_MAX_ITEMS" in e["message"] for e in body["errors"]), body


async def test_config_apply_stores_foreach_verbatim(client, db: AsyncSession, admin_user):
    for_each = _cfg(concurrency=4, distinct=True, onItemError="skip")
    doc = _config_doc(for_each)
    r = await client.post("/api/v1/config/apply", json={"config": doc}, headers=auth_headers(admin_user))
    assert r.status_code == 200 and r.json()["success"], r.text
    name = json.loads(doc)["spec"]["pipelines"][0]["name"]
    row = await Pipeline.get_by_name(db, "fe", name)
    assert row.steps[1]["forEach"] == for_each


def test_docs_mail_sync_example_validates():
    """The mail sync example on the pipelines docs page is a valid pipeline."""
    import pathlib
    import re

    import yaml

    from app.schemas.config import PipelineConfig

    page = pathlib.Path(__file__).resolve().parents[3] / "docs-mint/build-resources/pipelines.mdx"
    if not page.exists():
        pytest.skip("docs not in this checkout")
    blocks = re.findall(r"```yaml\n(.*?)```", page.read_text(), re.S)
    example = next(b for b in blocks if "name: sync" in b and "forEach" in b)
    (raw,) = yaml.safe_load(example)["pipelines"]
    config = PipelineConfig(**raw)
    errors = validate_pipeline_definition(
        config.steps, per_user=config.perUser, output_mapping=config.output_mapping()
    )
    assert errors == []


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

USER_TOKEN = "user-jwt-for-this-run"
BODY_SECRET = "BODY-SECRET-do-not-record"


class _FakeRedis:
    async def set(self, *a, **kw):
        return True

    async def get(self, *a):
        return None

    async def eval(self, *a):
        return 0

    async def delete(self, *a):
        return 0


class FakeConnector:
    """Stands in for connector_service.execute_operation: one call per item."""

    def __init__(self, handler=None):
        self.calls: list[dict] = []
        self.in_flight = 0
        self.max_in_flight = 0
        self.handler = handler

    async def execute_operation(self, *, db, connector, operation_name, parameters,
                                user_token=None, user_id=None):
        self.calls.append({"op": operation_name, "params": parameters,
                           "user_token": user_token, "user_id": user_id})
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self.handler:
                return await self.handler(operation_name, parameters, len(self.calls))
            await asyncio.sleep(0.001)
            return _ok({"echo": parameters})
        finally:
            self.in_flight -= 1


def _ok(body, status=200):
    return {"status_code": status, "body": body, "elapsed_ms": 1.0, "headers": {}}


@pytest.fixture
def fake_connector(monkeypatch):
    from app.services import connector_service as cs

    fake = FakeConnector()
    monkeypatch.setattr(cs.connector_service, "execute_operation", fake.execute_operation)

    async def get_by_name(db, namespace, name):
        return types.SimpleNamespace(namespace=namespace, name=name, is_active=True)

    monkeypatch.setattr(pr.Connector, "get_by_name", get_by_name)
    return fake


@pytest.fixture
def runner_env(db: AsyncSession, monkeypatch):
    @contextlib.asynccontextmanager
    async def fake_session():
        yield db

    async def fake_redis():
        return _FakeRedis()

    monkeypatch.setattr(pr, "AsyncSessionLocal", fake_session)
    monkeypatch.setattr(pr, "get_redis", fake_redis)


def _history(ids):
    return {"history": [{"messagesAdded": [{"message": {"id": i}}]} for i in ids]}


def _list_handler(ids):
    """A handler answering list-history with `ids` and get-message by echo."""
    async def handler(op, params, n):
        if op == "list-history":
            return _ok(_history(ids))
        await asyncio.sleep(0.001)
        return _ok({"id": params["id"], "snippet": BODY_SECRET})
    return handler


async def _run(db, user, steps, *, output_mapping=None):
    pipeline = Pipeline(
        user_id=user.id, namespace="fe", name=f"p-{uuid.uuid4().hex[:6]}",
        steps=steps, output_mapping=output_mapping, concurrency="parallel",
    )
    db.add(pipeline)
    await db.flush()
    outcome = await pr.run_pipeline(
        str(pipeline.id), {}, trigger_type="MANUAL", trigger_id="t",
        user_id=str(user.id), user_token=USER_TOKEN, sync=True,
    )
    row = (await db.execute(
        select(PipelineRun).where(PipelineRun.run_id == outcome["run_id"])
    )).scalar_one()
    await db.refresh(row)
    return outcome, row


def _messages_step(**for_each):
    return _foreach_step(forEach={
        "items.$": "steps.history.output.body.history[].messagesAdded[].message.id",
        "maxItems": 50, **for_each,
    })


def _summary(outcome, name="messages"):
    return next(s for s in outcome["steps"] if s["name"] == name)


async def test_output_is_in_input_order(db, test_user, runner_env, fake_connector):
    ids = [f"m{i}" for i in range(12)]

    async def handler(op, params, n):
        if op == "list-history":
            return _ok(_history(ids))
        # Later items finish first.
        await asyncio.sleep(0.002 * (len(ids) - ids.index(params["id"])))
        return _ok({"id": params["id"]})

    fake_connector.handler = handler
    outcome, _ = await _run(db, test_user, [_list_step(), _messages_step(concurrency=6)])
    assert outcome["status"] == "succeeded", outcome["error"]
    assert [r["body"]["id"] for r in outcome["output"]] == ids
    assert outcome["output"][0]["statusCode"] == 200


async def test_item_and_index_in_item_input(db, test_user, runner_env, fake_connector):
    fake_connector.handler = _list_handler(["a", "b", "c"])
    step = _messages_step()
    step["input"] = {"id.$": "item", "position.$": "index", "fixed": 1, "runUser.$": "run.userId"}
    outcome, _ = await _run(db, test_user, [_list_step(), step])
    assert outcome["status"] == "succeeded", outcome["error"]
    got = sorted((c["params"]["id"], c["params"]["position"]) for c in fake_connector.calls[1:])
    assert got == [("a", 0), ("b", 1), ("c", 2)]
    assert all(c["params"]["fixed"] == 1 and c["params"]["runUser"] == str(test_user.id)
               for c in fake_connector.calls[1:])


async def test_distinct_drops_repeats(db, test_user, runner_env, fake_connector):
    fake_connector.handler = _list_handler(["a", "b", "a", "c", "b"])
    outcome, _ = await _run(db, test_user, [_list_step(), _messages_step(distinct=True)])
    assert outcome["status"] == "succeeded", outcome["error"]
    assert [r["body"]["id"] for r in outcome["output"]] == ["a", "b", "c"]
    assert len(fake_connector.calls) == 1 + 3
    summary = _summary(outcome)
    assert summary["itemCount"] == 5 and summary["distinctCount"] == 3
    assert summary["succeededCount"] == 3 and summary["skippedCount"] == 0


async def test_distinct_counts_toward_max_items(db, test_user, runner_env, fake_connector):
    # 6 items, 3 distinct: fits maxItems 3 only after dropping repeats.
    fake_connector.handler = _list_handler(["a", "b", "c", "a", "b", "c"])
    outcome, _ = await _run(db, test_user, [_list_step(), _messages_step(maxItems=3, distinct=True)])
    assert outcome["status"] == "succeeded", outcome["error"]


async def test_concurrency_is_limited(db, test_user, runner_env, fake_connector):
    fake_connector.handler = _list_handler([f"m{i}" for i in range(20)])
    outcome, _ = await _run(db, test_user, [_list_step(), _messages_step(concurrency=3)])
    assert outcome["status"] == "succeeded", outcome["error"]
    assert fake_connector.max_in_flight == 3
    assert _summary(outcome)["concurrency"] == 3


async def test_default_concurrency_and_runtime_cap(db, test_user, runner_env, fake_connector, monkeypatch):
    fake_connector.handler = _list_handler([f"m{i}" for i in range(20)])
    monkeypatch.setattr(settings, "pipeline_foreach_default_concurrency", 2)
    outcome, _ = await _run(db, test_user, [_list_step(), _messages_step()])
    assert outcome["status"] == "succeeded", outcome["error"]
    assert fake_connector.max_in_flight == 2

    # A cap lowered after the pipeline was saved still applies at run time.
    fake_connector.max_in_flight = 0
    monkeypatch.setattr(settings, "pipeline_foreach_max_concurrency", 4)
    outcome, _ = await _run(db, test_user, [_list_step(), _messages_step(concurrency=10)])
    assert outcome["status"] == "succeeded", outcome["error"]
    assert fake_connector.max_in_flight == 4


async def test_too_many_items_fails_with_paging_advice(db, test_user, runner_env, fake_connector):
    fake_connector.handler = _list_handler([f"m{i}" for i in range(6)])
    outcome, row = await _run(db, test_user, [_list_step(), _messages_step(maxItems=5)])
    assert outcome["status"] == "failed"
    assert "6 items, more than maxItems (5)" in outcome["error"]
    assert "Page the list step to at most maxItems and take the cursor from the last item" in outcome["error"]
    assert len(fake_connector.calls) == 1  # no item ran
    assert _summary(outcome)["errorCode"] == "too_many_items"
    assert row.status == "failed"


async def test_output_over_byte_limit_fails_and_is_not_truncated(
    db, test_user, runner_env, fake_connector, monkeypatch
):
    monkeypatch.setattr(settings, "pipeline_foreach_max_output_bytes", 500)
    fake_connector.handler = _list_handler([f"m{i}" for i in range(20)])
    outcome, row = await _run(db, test_user, [_list_step(), _messages_step(concurrency=2)])
    assert outcome["status"] == "failed"
    assert "PIPELINE_FOREACH_MAX_OUTPUT_BYTES" in outcome["error"]
    assert "never truncated" in outcome["error"]
    assert _summary(outcome)["errorCode"] == "output_too_large"
    assert outcome["output"] is None and row.output is None
    assert len(fake_connector.calls) < 21  # stopped early


async def test_empty_and_null_lists(db, test_user, runner_env, fake_connector):
    fake_connector.handler = _list_handler([])
    outcome, _ = await _run(db, test_user, [_list_step(), _messages_step()])
    assert outcome["status"] == "succeeded" and outcome["output"] == []

    step = _messages_step(**{"items.$": "steps.history.output.body.missing"})
    outcome, _ = await _run(db, test_user, [_list_step(), step])
    assert outcome["status"] == "succeeded" and outcome["output"] == []
    assert _summary(outcome)["itemCount"] == 0


async def test_items_not_an_array_fails(db, test_user, runner_env, fake_connector):
    fake_connector.handler = _list_handler(["a"])
    step = _messages_step(**{"items.$": "steps.history.output.statusCode"})
    outcome, _ = await _run(db, test_user, [_list_step(), step])
    assert outcome["status"] == "failed"
    assert "must resolve to an array, got int" in outcome["error"]


def _failing_handler(ids, fail_ids, status=404):
    async def handler(op, params, n):
        if op == "list-history":
            return _ok(_history(ids))
        await asyncio.sleep(0.001)
        if params["id"] in fail_ids:
            return _ok({"error": BODY_SECRET}, status=status)
        return _ok({"id": params["id"]})
    return handler


async def test_skip_leaves_failed_items_out(db, test_user, runner_env, fake_connector):
    fake_connector.handler = _failing_handler(["a", "b", "c", "d"], {"b", "d"})
    outcome, row = await _run(db, test_user, [_list_step(), _messages_step(onItemError="skip")])
    assert outcome["status"] == "succeeded", outcome["error"]
    assert [r["body"]["id"] for r in outcome["output"]] == ["a", "c"]
    summary = _summary(outcome)
    assert summary["succeededCount"] == 2 and summary["skippedCount"] == 2
    assert summary["errorCodes"] == {"upstream_status": 2}
    assert summary["statusCodes"] == {"404": 2}
    assert "error" not in summary
    assert BODY_SECRET not in json.dumps(row.steps)


async def test_each_result_carries_its_index(db, test_user, runner_env, fake_connector):
    """`index` is the position in the list the step ran over (after distinct),
    so results still line up with that list when failed items are skipped."""
    fake_connector.handler = _failing_handler(["a", "b", "a", "c", "d"], {"b"})
    outcome, row = await _run(
        db, test_user, [_list_step(), _messages_step(distinct=True, onItemError="skip")]
    )
    assert outcome["status"] == "succeeded", outcome["error"]
    # Ran over [a, b, c, d]; b (index 1) failed and was skipped.
    assert [(r["index"], r["body"]["id"]) for r in outcome["output"]] == [(0, "a"), (2, "c"), (3, "d")]
    assert set(outcome["output"][0]) == {"index", "statusCode", "body", "elapsedMs"}


async def test_skip_still_respects_allow_statuses(db, test_user, runner_env, fake_connector):
    fake_connector.handler = _failing_handler(["a", "b"], {"b"})
    step = _messages_step(onItemError="skip")
    step["allowStatuses"] = [404]
    outcome, _ = await _run(db, test_user, [_list_step(), step])
    assert outcome["status"] == "succeeded"
    assert [r["statusCode"] for r in outcome["output"]] == [200, 404]


async def test_fail_cancels_in_flight_items(db, test_user, runner_env, fake_connector):
    finished: list[str] = []
    ids = ["slow1", "bad", "slow2", "never1", "never2"]

    async def handler(op, params, n):
        if op == "list-history":
            return _ok(_history(ids))
        if params["id"] == "bad":
            await asyncio.sleep(0.01)
            return _ok({"error": BODY_SECRET}, status=500)
        await asyncio.sleep(5)
        finished.append(params["id"])
        return _ok({"id": params["id"]})

    fake_connector.handler = handler
    outcome, row = await _run(db, test_user, [_list_step(), _messages_step(concurrency=3)])
    assert outcome["status"] == "failed"
    assert finished == []  # slow items were cancelled, not waited for
    called = {c["params"].get("id") for c in fake_connector.calls[1:]}
    assert "never2" not in called
    assert "forEach item 1 of 5 failed: upstream_status 500" in outcome["error"]
    summary = _summary(outcome)
    assert summary["status"] == "failed" and summary["errorCode"] == "upstream_status"
    assert summary["statusCodes"] == {"500": 1}
    # The 500-character body summary single steps carry is not here.
    assert BODY_SECRET not in outcome["error"]
    assert BODY_SECRET not in json.dumps(row.steps) and BODY_SECRET not in (row.error or "")


async def test_zero_concurrency_at_run_time_fails_instead_of_skipping_work(
    db, test_user, runner_env, fake_connector, monkeypatch
):
    fake_connector.handler = _list_handler(["a", "b"])
    monkeypatch.setattr(settings, "pipeline_foreach_default_concurrency", 0)
    outcome, _ = await _run(db, test_user, [_list_step(), _messages_step()])
    assert outcome["status"] == "failed"
    assert _summary(outcome)["errorCode"] == "bad_concurrency"
    assert len(fake_connector.calls) == 1  # no item ran


async def test_function_fail_waits_for_running_items_and_starts_no_more(
    db, test_user, runner_env, monkeypatch
):
    """A running function job can't be stopped, so fail mode waits for the
    items already running before reporting failure, and starts no new ones."""
    from app.services import queue_service as qs

    started: list[int] = []
    finished: list[int] = []

    async def enqueue_and_wait(**kw):
        n = kw["input_data"]["n"]
        started.append(n)
        if n == 1:
            await asyncio.sleep(0.01)
            raise RuntimeError("boom")
        await asyncio.sleep(0.05)
        finished.append(n)
        return n

    monkeypatch.setattr(qs.queue_service, "enqueue_and_wait", enqueue_and_wait)
    step = {
        "name": "each", "type": "function", "function": "ns/f",
        "forEach": {"items.$": "input.numbers", "maxItems": 10, "concurrency": 3},
        "input": {"n.$": "item"},
    }
    pipeline = Pipeline(user_id=test_user.id, namespace="fe", name=f"d-{uuid.uuid4().hex[:6]}",
                        steps=[step], concurrency="parallel")
    db.add(pipeline)
    await db.flush()
    outcome = await pr.run_pipeline(
        str(pipeline.id), {"numbers": [0, 1, 2, 3, 4]}, trigger_type="MANUAL", trigger_id="t",
        user_id=str(test_user.id), user_token=USER_TOKEN, sync=True,
    )
    assert outcome["status"] == "failed"
    assert "forEach item 1 of 5 failed: function_error" in outcome["error"]
    assert sorted(started) == [0, 1, 2]       # 3 and 4 never started
    assert sorted(finished) == [0, 2]         # the running ones were waited for


async def test_function_item_that_times_out_cancels_its_job(db, test_user, runner_env, monkeypatch):
    from app.services import queue_service as qs

    cancelled: list[str] = []
    ids: dict[int, str] = {}

    async def enqueue_and_wait(**kw):
        ids[kw["input_data"]["n"]] = kw["execution_id"]
        if kw["input_data"]["n"] == 1:
            raise TimeoutError("waited too long")
        return kw["input_data"]["n"]

    async def cancel_job(job_id):
        cancelled.append(job_id)

    monkeypatch.setattr(qs.queue_service, "enqueue_and_wait", enqueue_and_wait)
    monkeypatch.setattr(qs.queue_service, "cancel_job", cancel_job)
    step = {
        "name": "each", "type": "function", "function": "ns/f",
        "forEach": {"items.$": "input.numbers", "maxItems": 10, "onItemError": "skip"},
        "input": {"n.$": "item"},
    }
    pipeline = Pipeline(user_id=test_user.id, namespace="fe", name=f"c-{uuid.uuid4().hex[:6]}",
                        steps=[step], concurrency="parallel")
    db.add(pipeline)
    await db.flush()
    outcome = await pr.run_pipeline(
        str(pipeline.id), {"numbers": [0, 1, 2]}, trigger_type="MANUAL", trigger_id="t",
        user_id=str(test_user.id), user_token=USER_TOKEN, sync=True,
    )
    assert outcome["status"] == "succeeded", outcome["error"]
    assert outcome["steps"][0]["errorCodes"] == {"timeout": 1}
    assert cancelled == [ids[1]]  # only the item whose wait timed out


async def test_cancelled_run_cancels_its_function_items_jobs(db, test_user, runner_env, monkeypatch):
    from app.services import queue_service as qs

    cancelled: list[str] = []
    waiting: dict[str, asyncio.Event] = {}
    both_waiting = asyncio.Event()

    async def enqueue_and_wait(**kw):
        waiting[kw["execution_id"]] = asyncio.Event()
        if len(waiting) == 2:
            both_waiting.set()
        await asyncio.sleep(30)

    async def cancel_job(job_id):
        cancelled.append(job_id)

    monkeypatch.setattr(qs.queue_service, "enqueue_and_wait", enqueue_and_wait)
    monkeypatch.setattr(qs.queue_service, "cancel_job", cancel_job)
    step = {
        "name": "each", "type": "function", "function": "ns/f",
        "forEach": {"items.$": "input.numbers", "maxItems": 10, "concurrency": 2},
        "input": {"n.$": "item"},
    }
    pipeline = Pipeline(user_id=test_user.id, namespace="fe", name=f"k-{uuid.uuid4().hex[:6]}",
                        steps=[step], concurrency="parallel")
    db.add(pipeline)
    await db.flush()
    task = asyncio.create_task(pr.run_pipeline(
        str(pipeline.id), {"numbers": [0, 1, 2, 3]}, trigger_type="MANUAL", trigger_id="t",
        user_id=str(test_user.id), user_token=USER_TOKEN, sync=True,
    ))
    await asyncio.wait_for(both_waiting.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sorted(cancelled) == sorted(waiting)  # both in-flight jobs, none other


async def test_single_connector_step_error_keeps_its_body_summary(db, test_user, runner_env, fake_connector):
    """Unchanged for steps without forEach."""
    async def handler(op, params, n):
        return _ok({"error": "visible detail"}, status=500)

    fake_connector.handler = handler
    outcome, _ = await _run(db, test_user, [_list_step()])
    assert outcome["status"] == "failed" and "visible detail" in outcome["error"]


async def test_retry_applies_per_item(db, test_user, runner_env, fake_connector):
    attempts: dict[str, int] = {}

    async def handler(op, params, n):
        if op == "list-history":
            return _ok(_history(["a", "b", "c"]))
        attempts[params["id"]] = attempts.get(params["id"], 0) + 1
        if params["id"] == "b" and attempts["b"] < 3:
            return _ok({"error": BODY_SECRET}, status=503)
        return _ok({"id": params["id"]})

    fake_connector.handler = handler
    step = _messages_step()
    step["retry"] = {"maxAttempts": 3, "backoff": "none"}
    outcome, _ = await _run(db, test_user, [_list_step(), step])
    assert outcome["status"] == "succeeded", outcome["error"]
    assert attempts == {"a": 1, "b": 3, "c": 1}
    assert [r["body"]["id"] for r in outcome["output"]] == ["a", "b", "c"]


async def test_retries_exhausted_on_one_item_then_skip(db, test_user, runner_env, fake_connector):
    attempts: dict[str, int] = {}

    async def handler(op, params, n):
        if op == "list-history":
            return _ok(_history(["a", "b"]))
        attempts[params["id"]] = attempts.get(params["id"], 0) + 1
        if params["id"] == "b":
            return _ok({}, status=503)
        return _ok({"id": params["id"]})

    fake_connector.handler = handler
    step = _messages_step(onItemError="skip")
    step["retry"] = {"maxAttempts": 2}
    outcome, _ = await _run(db, test_user, [_list_step(), step])
    assert outcome["status"] == "succeeded"
    assert attempts == {"a": 1, "b": 2}
    assert _summary(outcome)["statusCodes"] == {"503": 1}


async def test_transport_errors_are_retried_item_errors(db, test_user, runner_env, fake_connector):
    import httpx

    attempts = {"n": 0}

    async def handler(op, params, n):
        if op == "list-history":
            return _ok(_history(["a"]))
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise httpx.ReadTimeout("slow")
        return _ok({"id": params["id"]})

    fake_connector.handler = handler
    step = _messages_step()
    step["retry"] = {"maxAttempts": 2}
    outcome, _ = await _run(db, test_user, [_list_step(), step])
    assert outcome["status"] == "succeeded", outcome["error"]
    assert attempts["n"] == 2


async def test_every_item_runs_with_the_run_users_credentials(db, test_user, runner_env, fake_connector):
    """A perUser run executes as its user: each item's connector call gets that
    user's token and id, so per-user OAuth resolves per item."""
    fake_connector.handler = _list_handler(["a", "b", "c"])
    outcome, _ = await _run(db, test_user, [_list_step(), _messages_step()])
    assert outcome["status"] == "succeeded", outcome["error"]
    items = fake_connector.calls[1:]
    assert len(items) == 3
    assert all(c["user_token"] == USER_TOKEN and c["user_id"] == str(test_user.id) for c in items)


async def test_nothing_from_items_is_recorded(db, test_user, runner_env, fake_connector):
    ids = [f"ID-SECRET-{i}" for i in range(4)]

    async def handler(op, params, n):
        if op == "list-history":
            return _ok(_history(ids))
        if op == "get-message":
            if params["id"] == ids[2]:
                return _ok({"error": BODY_SECRET}, status=404)
            return _ok({"id": params["id"], "raw": BODY_SECRET})
        return _ok({"accepted": len(params["messages"])})  # ingest

    fake_connector.handler = handler
    ingest = {"name": "ingest", "type": "connector", "connector": "down/api",
              "operation": "ingest-batch", "input": {"messages.$": "steps.messages.output[].body"}}
    outcome, row = await _run(
        db, test_user,
        [_list_step(), _messages_step(onItemError="skip"), ingest],
        output_mapping={"output.$": "{count: length(steps.messages.output)}"},
    )
    assert outcome["status"] == "succeeded", outcome["error"]
    assert row.output == {"count": 3}
    assert fake_connector.calls[-1]["params"]["messages"][0]["raw"] == BODY_SECRET
    recorded = json.dumps({"steps": row.steps, "error": row.error, "output": row.output,
                           "input": row.input})
    assert BODY_SECRET not in recorded
    assert not any(i in recorded for i in ids)
    summary = _summary(outcome)
    assert set(summary) <= {
        "name", "type", "status", "startedAt", "durationMs", "itemCount", "distinctCount",
        "succeededCount", "skippedCount", "concurrency", "errorCodes", "statusCodes",
    }
    assert summary["durationMs"] >= 0


async def test_function_foreach(db, test_user, runner_env, monkeypatch):
    from app.services import queue_service as qs

    calls = []

    async def enqueue_and_wait(**kw):
        calls.append(kw)
        if kw["input_data"]["n"] == 1:
            raise RuntimeError(f"boom {BODY_SECRET}")
        return {"double": kw["input_data"]["n"] * 2}

    monkeypatch.setattr(qs.queue_service, "enqueue_and_wait", enqueue_and_wait)
    step = {
        "name": "each", "type": "function", "function": "ns/double",
        "forEach": {"items.$": "input.numbers", "maxItems": 10, "onItemError": "skip"},
        "input": {"n.$": "item", "i.$": "index"},
    }
    pipeline = Pipeline(user_id=test_user.id, namespace="fe", name=f"f-{uuid.uuid4().hex[:6]}",
                        steps=[step], concurrency="parallel")
    db.add(pipeline)
    await db.flush()
    outcome = await pr.run_pipeline(
        str(pipeline.id), {"numbers": [0, 1, 2]}, trigger_type="MANUAL", trigger_id="t",
        user_id=str(test_user.id), user_token=USER_TOKEN, sync=True,
    )
    assert outcome["status"] == "succeeded", outcome["error"]
    assert outcome["output"] == [
        {"index": 0, "output": {"double": 0}},
        {"index": 2, "output": {"double": 4}},
    ]
    assert sorted(c["input_data"]["i"] for c in calls) == [0, 1, 2]
    assert len({c["execution_id"] for c in calls}) == 3
    summary = outcome["steps"][0]
    assert summary["errorCodes"] == {"function_error": 1}
    assert "executionId" not in summary
    assert BODY_SECRET not in json.dumps(outcome["steps"])


async def test_run_timeout_cancels_items(db, test_user, runner_env, fake_connector):
    started = asyncio.Event()

    async def handler(op, params, n):
        if op == "list-history":
            return _ok(_history(["a", "b"]))
        started.set()
        await asyncio.sleep(30)
        return _ok({})

    fake_connector.handler = handler
    pipeline = Pipeline(user_id=test_user.id, namespace="fe", name=f"t-{uuid.uuid4().hex[:6]}",
                        steps=[_list_step(), _messages_step()], concurrency="parallel")
    db.add(pipeline)
    await db.flush()
    task = asyncio.create_task(pr.run_pipeline(
        str(pipeline.id), {}, trigger_type="MANUAL", trigger_id="t",
        user_id=str(test_user.id), user_token=USER_TOKEN, sync=True,
    ))
    await asyncio.wait_for(started.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert fake_connector.in_flight == 0
