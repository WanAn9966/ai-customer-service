# 来源：公众号@小林coding
# 后端八股网站：xiaolincoding.com
# Agent网站：xiaolinnote.com
# 简历模版：jianli.xiaolinnote.com
from app.db import operations, repository
from app.db.models import Conversation, Ticket
from app.tools.builtin.tickets import create_ticket


def test_conversation_id_hidden_from_model_schema():
    # InjectedToolArg 的参数不应出现在暴露给 LLM 的 args schema 里。
    #
    # 注意:get_input_schema() 返回的是「完整」输入 schema(含 InjectedToolArg 参数,
    # 因为 ainvoke 时仍需要这个值),不会做注入参数过滤——实测(langchain-core 1.4.9)
    # 其 properties 里包含用户、会话和操作标识。
    # 真正「模型可见」的 schema 是 tool_call_schema(BaseTool.args 属性、以及
    # bind_tools 时 convert_to_openai_tool 用的都是它),它才会按 InjectedToolArg
    # 过滤掉注入参数——实测其 properties 只剩 description/ticket_type,
    # 与 convert_to_openai_tool(create_ticket) 生成的 OpenAI function schema 一致。
    # 故本测试断言用 tool_call_schema,才是对「模型看不到 conversation_id」的正确验证。
    schema = create_ticket.tool_call_schema.model_json_schema()
    props = schema.get("properties", {})
    assert "description" in props and "ticket_type" in props
    assert set(props) == {"description", "ticket_type"}


async def test_create_ticket_injects_conversation_id_and_writes(db_session_factory, db_clean):
    async with db_session_factory() as s:
        conv = Conversation(user_id="u1")
        s.add(conv)
        await s.commit()
        cid = conv.id
    mid = await repository.append_message(cid, "user", "商品损坏要退货")
    data = dict(description="商品损坏要退货", ticket_type="售后")
    op = await operations.issue("u1", cid, mid, "confirm_ticket", dict(data, tool_call_id="c1"))
    r = await create_ticket.ainvoke(dict(data, user_id="u1", conversation_id=cid, operation_id=op))
    assert r["ticket_no"].startswith("T")
    async with db_session_factory() as s:
        t = await s.get(Ticket, r["ticket_no"])
        assert t is not None and t.conversation_id == cid


async def test_ch08_evidence_scoped_to_confirmation(db_session_factory, _test_engine):
    from app.tools import engine, registry
    from scripts.eval_ch08 import ticket_evidence

    specs = {"create_ticket": registry.get_builtin_spec("create_ticket")}
    for confirmed, status, result in [(True, "成功", "SUCCEEDED"), (False, "权限拒绝", "CANCELLED")]:
        cid = await repository.create_conversation("u1")
        mid = await repository.append_message(cid, "user", "催发货")
        data = dict(description="催发货", ticket_type="咨询")
        op = await operations.issue("u1", cid, mid, "confirm_ticket", dict(data, tool_call_id="c1"))
        if not confirmed:
            await operations.finish("u1", cid, op, "confirm_ticket", data, False)
        await engine.execute_tool_call(dict(name="create_ticket", id="c1", args=data), cid, specs,
                                       confirmed=confirmed, user_id="u1", operation_id=op)
        receipt = await operations.lookup("u1", cid, op)
        assert await ticket_evidence(_test_engine, cid, op, status) == (int(confirmed), result, receipt.ticket_no)
        assert await ticket_evidence(_test_engine, cid, "wrong", status) == (int(confirmed), None, None)
