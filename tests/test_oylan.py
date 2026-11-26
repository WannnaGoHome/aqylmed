import json
import httpx
import pytest
from app.core.config import settings
from app.core.errors import AIResponseError, ConfigurationError
from app.services.oylan_ai_service import OylanAIService
from app.services.factory import get_ai_service
from tests.test_services import GOOD
from tests.test_pipeline_optimization import segments


def service(response=None, status=201, cleanup_status=204):
    calls=[]
    def handle(req):
        calls.append(req)
        if req.method=='DELETE':return httpx.Response(cleanup_status)
        if req.url.path.endswith('/interactions/'):
            return httpx.Response(status,json=[{'response':response or {'content':GOOD,'prompt_token_count':123,'output_token_count':45}}])
        return httpx.Response(201,json={'id':len(calls)})
    client=httpx.Client(base_url='https://oylan.nu.edu.kz/api/v1/',transport=httpx.MockTransport(handle))
    return OylanAIService(client=client),calls


def test_schema_isolation_and_cleanup():
    s,calls=service()
    for _ in range(2):
        out,usage=s.generate_consultation_output('Нет температуры')
        assert usage.input_tokens==123 and usage.output_tokens==45
    creates=[json.loads(c.content) for c in calls if c.url.path.endswith('/assistant/')]
    assert len(creates)==2 and creates[0]['name']!=creates[1]['name']
    from urllib.parse import parse_qs
    assert 'JSON Schema' in parse_qs(calls[1].content.decode())['content'][0]
    assert creates[0]['system_instructions']==''
    assert creates[0]['websearch_enabled'] is False
    assert creates[0]['context']==''
    assert [c.method for c in calls]==['POST','POST','DELETE']*2


@pytest.mark.parametrize('status,error',[(401,ConfigurationError),(402,AIResponseError),(429,AIResponseError),(500,AIResponseError)])
def test_http_errors_no_repeat_and_cleanup(status,error):
    s,calls=service(status=status)
    with pytest.raises(error):s.generate_consultation_output('test')
    assert len(calls)==3 and calls[-1].method=='DELETE'


def test_invalid_json_not_saved():
    s,calls=service({'content':'not json'})
    with pytest.raises(AIResponseError):s.generate_consultation_output('test')
    assert calls[-1].method=='DELETE'


def test_role_mismatch_preserves_text_warning():
    data=json.loads(GOOD)|{'roles':['doctor']}
    s,_=service({'content':json.dumps(data)})
    out,_=s.generate_audio_output(segments())
    assert out.roles==['unknown','unknown']
    assert any('соответствие ролей' in x for x in out.medical_document.missing_information)


def test_cleanup_failure_preserves_result():
    s,_=service(cleanup_status=500)
    out,_=s.generate_consultation_output('test')
    assert out.medical_document


def test_limit_before_network(monkeypatch):
    monkeypatch.setattr(settings,'llm_max_input_chars',1000)
    s,calls=service()
    with pytest.raises(AIResponseError):s.generate_consultation_output('a'*1001)
    assert not calls


def test_factory_missing_key_no_gemini_fallback(monkeypatch):
    monkeypatch.setattr(settings,'llm_provider','oylan')
    monkeypatch.setattr(settings,'oylan_api_key',None)
    get_ai_service.cache_clear()
    with pytest.raises(ConfigurationError,match='OYLAN'):get_ai_service()
    get_ai_service.cache_clear()


def test_truncation_rejected():
    s,_=service({'content':GOOD[:-10],'output_token_count':settings.llm_max_output_tokens})
    with pytest.raises(AIResponseError,match='лимита'):s.generate_consultation_output('test')


def test_timeout_not_retried():
    calls=[]
    def handle(req):
        calls.append(req)
        if req.method=='DELETE':return httpx.Response(204)
        if req.url.path.endswith('/interactions/'):raise httpx.ReadTimeout('secret',request=req)
        return httpx.Response(201,json={'id':1})
    s=OylanAIService(client=httpx.Client(base_url='https://oylan.nu.edu.kz/api/v1/',transport=httpx.MockTransport(handle)))
    with pytest.raises(AIResponseError) as exc:s.generate_consultation_output('test')
    assert 'secret' not in str(exc.value)
    assert [c.method for c in calls]==['POST','POST','DELETE']


def test_unknown_price_not_gemini_price(monkeypatch):
    from app.services.usage_service import llm_cost
    monkeypatch.setattr(settings,'llm_prices_per_million',{})
    assert llm_cost('Oylan',1000,100)==0


def test_literal_newlines_in_template_json_are_preserved():
    from app.services.uploaded_template_service import InferredTemplateValues, ParagraphMap
    raw='{"values":{"p1":"ФИО: Тестовый Пациент\nВозраст: Не указано"}}'
    s,_=service({'content':raw})
    result,_=s._generate_structured('fill','synthetic',InferredTemplateValues,response_schema=ParagraphMap)
    assert result.fields[0].value=='ФИО: Тестовый Пациент\nВозраст: Не указано'


@pytest.mark.parametrize('raw', ['{"values":{"p1":"unfinished', '{"values":{"p1":123}}'])
def test_template_json_still_rejects_truncation_and_wrong_types(raw):
    from app.services.uploaded_template_service import InferredTemplateValues, ParagraphMap
    s,_=service({'content':raw})
    with pytest.raises(AIResponseError):
        s._generate_structured('fill','synthetic',InferredTemplateValues,response_schema=ParagraphMap)


def test_complete_valid_json_not_rejected_by_usage_counter():
    s,_=service({'content':GOOD,'output_token_count':settings.llm_max_output_tokens+500})
    out,usage=s.generate_consultation_output('test')
    assert out.medical_document
    assert usage.output_tokens==settings.llm_max_output_tokens+500


def test_connect_failure_retries_before_submission(monkeypatch):
    monkeypatch.setattr('app.services.oylan_ai_service.time.sleep',lambda _:None)
    calls=[]
    def handle(req):
        calls.append(req)
        if len(calls)==1:raise httpx.ConnectError('network')
        if req.method=='DELETE':return httpx.Response(204)
        if req.url.path.endswith('/interactions/'):
            return httpx.Response(200,json={'response':{'content':GOOD}})
        return httpx.Response(201,json={'id':1})
    s=OylanAIService(client=httpx.Client(base_url='https://oylan.nu.edu.kz/api/v1/',transport=httpx.MockTransport(handle)))
    s.generate_consultation_output('synthetic')
    assert len([r for r in calls if r.url.path.endswith('/interactions/')])==1
    assert len(calls)==4


def test_invalid_template_output_is_recoverable_with_usage():
    from app.core.errors import AIStructuredOutputError
    from app.services.uploaded_template_service import InferredTemplateValues, ParagraphMap
    s,_=service({'content':'not JSON','prompt_token_count':17,'output_token_count':19})
    with pytest.raises(AIStructuredOutputError) as caught:
        s._generate_structured('fill','synthetic',InferredTemplateValues,response_schema=ParagraphMap)
    assert caught.value.usage.input_tokens==17
    assert caught.value.usage.output_tokens==19


def test_json_example_in_unfinished_reasoning_is_not_a_result():
    from app.core.errors import AIStructuredOutputError
    from app.services.uploaded_template_service import InferredTemplateValues
    s,_=service({'content':'Нужно решить, пропускать ли заголовок. Например {"values":{}}. Но нужно подумать.'})
    with pytest.raises(AIStructuredOutputError):
        s._generate_structured('fill','synthetic',InferredTemplateValues)


def test_explicit_thinking_block_is_separated_from_final_json():
    s,_=service({'content':'<think>example {}</think>\n'+GOOD})
    out,_=s.generate_consultation_output('test')
    assert out.medical_document
