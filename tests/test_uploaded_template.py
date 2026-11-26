import io
from types import SimpleNamespace
from docx import Document
import pytest
from app.services.uploaded_template_service import load_template, fill_template, TemplateError, example_template, TemplateValues
from app.services.gemini_ai_service import LLMUsage
from app.core.errors import AIResponseError
from tests.test_consultations import create_text
from tests.conftest import make_user, auth_headers


@pytest.fixture(autouse=True)
def clear_template_cache():
    from app.services.uploaded_template_service import _part_cache
    _part_cache.clear()
    yield
    _part_cache.clear()


def template():
    d=Document();p=d.add_paragraph('Жалобы: ');p.add_run('{{Жа').bold=True;p.add_run('лобы}}')
    d.add_table(rows=1,cols=1).cell(0,0).text='{{Жалобы}} / {{Нет данных}}'
    d.sections[0].header.paragraphs[0].text='{{Жалобы}}'
    b=io.BytesIO();d.save(b);return b.getvalue()


class FakeTemplateAI:
    provider_name='fake'
    def _generate_structured(self,system,contents,schema,**kwargs):
        assert 'Не добавляй' in system
        return TemplateValues(values={'Жалобы':'Кашель','Нет данных':''}),LLMUsage('test',10,20)


def test_fill_preserves_runs_tables_headers_and_missing():
    c=SimpleNamespace(patient_name='Тест',doctor_name='Врач',consultation_date='2026-11-24',dialogue_text='Кашель',medical_document=None,output_locale='ru')
    body,usage=fill_template(template(),c,FakeTemplateAI())
    d=Document(io.BytesIO(body))
    assert d.paragraphs[0].text=='Жалобы: Кашель'
    assert d.paragraphs[0].runs[1].bold
    assert d.tables[0].cell(0,0).text=='Кашель / Не указано'
    assert d.sections[0].header.paragraphs[0].text=='Кашель'
    assert 'Черновик' in d.paragraphs[-1].text


def test_invalid_and_empty_templates():
    with pytest.raises(TemplateError):load_template(b'not docx')
    d=Document();d.add_paragraph('');b=io.BytesIO();d.save(b)
    with pytest.raises(TemplateError,match='пуст'):load_template(b.getvalue())
    assert 'Жалобы' in load_template(example_template())[2]


def test_api_fill_and_access(client,doctor,monkeypatch):
    cid=create_text(client,doctor)
    monkeypatch.setattr('app.services.factory.get_ai_service',lambda:FakeTemplateAI())
    url=f'/api/consultations/{cid}/fill-template'
    r=client.post(url,headers=doctor,files={'file':('template.docx',template())})
    assert r.status_code==200,r.text
    assert Document(io.BytesIO(r.content)).paragraphs[0].text=='Жалобы: Кашель'
    assert client.post(url,files={'file':('template.docx',template())}).status_code==401
    make_user('other@clinic.kz');other=auth_headers(client,'other@clinic.kz')
    assert client.post(url,headers=other,files={'file':('template.docx',template())}).status_code==404
    assert client.post(url,headers=doctor,files={'file':('template.pdf',b'bad')}).status_code==415
    assert client.get(f'/api/consultations/{cid}/template-example',headers=doctor).status_code==200


def test_model_failure_leaves_consultation_unchanged(client,doctor,monkeypatch):
    cid=create_text(client,doctor)
    before=client.get(f'/api/consultations/{cid}',headers=doctor).json()
    class Broken(FakeTemplateAI):
        def _generate_structured(self,*args,**kwargs):raise AIResponseError('Ошибка ИИ')
    monkeypatch.setattr('app.services.factory.get_ai_service',lambda:Broken())
    r=client.post(f'/api/consultations/{cid}/fill-template',headers=doctor,files={'file':('template.docx',template())})
    assert r.status_code==502
    after=client.get(f'/api/consultations/{cid}',headers=doctor).json()
    assert before['document']==after['document'] and before['status']==after['status']


def test_missing_fields_rejected():
    class Incomplete(FakeTemplateAI):
        def _generate_structured(self,*args,**kwargs):return TemplateValues(values={'Жалобы':'Кашель'}),LLMUsage('test')
    c=SimpleNamespace(patient_name='Тест',doctor_name='Врач',consultation_date='2026-11-24',dialogue_text='Кашель',medical_document=None,output_locale='ru')
    with pytest.raises(AIResponseError,match='неполный'):fill_template(template(),c,Incomplete())


def test_unmarked_template_infers_table_cells_preserving_layout():
    import json
    from app.services.uploaded_template_service import InferredTemplateValues
    d=Document();d.add_heading('Осмотр',0)
    d.add_paragraph('Анамнез:').runs[0].bold=True
    t=d.add_table(rows=2,cols=2)
    t.cell(0,0).text='Жалобы';t.cell(1,0).text='Аллергия'
    b=io.BytesIO();d.save(b)
    class Infer:
        def _generate_structured(self,system,contents,schema,**kwargs):
            data=json.loads(contents);ps=data['template']
            assert schema is InferredTemplateValues
            blanks=[int(p['key'][1:]) for p in ps if p.get('cell')==1 and p['text']=='']
            assert len(blanks)==2
            history=next(int(p['key'][1:]) for p in ps if p['text']=='Анамнез:')
            return schema(fields=[{'paragraph_id':blanks[0],'value':'Кашель'},
                                  {'paragraph_id':blanks[1],'value':'Не указано'},
                                  {'paragraph_id':history,'value':'Два дня'}]),LLMUsage('test')
    c=SimpleNamespace(patient_name='Тест',doctor_name='Врач',consultation_date='2026-11-25',dialogue_text='Кашель два дня',medical_document=None,output_locale='ru')
    result,_=fill_template(b.getvalue(),c,Infer());out=Document(io.BytesIO(result))
    assert out.paragraphs[0].text=='Осмотр'
    assert out.paragraphs[1].text=='Анамнез:\nДва дня'
    assert out.paragraphs[1].runs[0].bold
    assert out.tables[0].cell(0,0).text=='Жалобы'
    assert out.tables[0].cell(0,1).text=='Кашель'
    assert out.tables[0].cell(1,1).text=='Не указано'


@pytest.mark.parametrize('ids', [[9999]])
def test_unmarked_rejects_invalid_targets(ids):
    from app.services.uploaded_template_service import InferredTemplateValues
    d=Document();d.add_paragraph('Жалобы:');b=io.BytesIO();d.save(b)
    class Bad:
        def _generate_structured(self,*args,**kwargs):
            return InferredTemplateValues(fields=[{'paragraph_id':i,'value':'Кашель'} for i in ids]),LLMUsage('test')
    c=SimpleNamespace(patient_name='Тест',doctor_name='Врач',consultation_date='2026-11-25',dialogue_text='Кашель',medical_document=None,output_locale='ru')
    with pytest.raises(AIResponseError,match='одно поле'):
        fill_template(b.getvalue(),c,Bad())


def test_unmarked_merges_multiple_fields_in_one_paragraph():
    from app.services.uploaded_template_service import InferredTemplateValues
    d=Document();d.add_paragraph('ФИО:     Возраст:     ИИН:');b=io.BytesIO();d.save(b)
    class Multi:
        def _generate_structured(self,*args,**kwargs):
            return InferredTemplateValues(fields=[
                {'paragraph_id':0,'value':'ФИО: Тестовый Пациент'},
                {'paragraph_id':0,'value':'Возраст: Не указано'},
                {'paragraph_id':0,'value':'ИИН: Не указано'},
                {'paragraph_id':0,'value':'ИИН: Не указано'},
            ]),LLMUsage('test')
    c=SimpleNamespace(patient_name='Тестовый Пациент',doctor_name='Врач',consultation_date='2026-11-25',dialogue_text='Кашель',medical_document=None,output_locale='ru')
    out,_=fill_template(b.getvalue(),c,Multi())
    text=Document(io.BytesIO(out)).paragraphs[0].text
    assert 'ФИО: Тестовый Пациент\nВозраст: Не указано\nИИН: Не указано' in text
    assert text.count('ИИН: Не указано')==1


def test_inferred_map_response_and_invalid_keys():
    from app.services.uploaded_template_service import InferredTemplateValues
    from pydantic import ValidationError
    result=InferredTemplateValues.model_validate({'values':{'p19':'ФИО: Тест\nВозраст: Не указано'}})
    assert result.fields[0].paragraph_id==19
    with pytest.raises(ValidationError):
        InferredTemplateValues.model_validate({'values':{'unknown':'x'}})


def sample_consultation():
    return SimpleNamespace(patient_name='Тест', doctor_name='Врач', consultation_date='2026-11-25',
                           dialogue_text='Кашель', medical_document=None, output_locale='ru')


def test_marked_batches_and_usage_including_split_attempt():
    import json
    from app.core.errors import AIOutputLimitError
    d=Document()
    for i in range(17): d.add_paragraph('{{Поле '+str(i)+'}}')
    b=io.BytesIO();d.save(b)
    calls=[];recorded=[]
    class Limited:
        def _generate_structured(self,system,contents,schema,**kwargs):
            chunk=json.loads(contents)['fields'];calls.append(chunk)
            assert kwargs['max_output_tokens']==2048
            if chunk==['Поле '+str(i) for i in range(8,16)]:
                raise AIOutputLimitError('limit',LLMUsage('test',5,2048))
            return TemplateValues(values={f:'Значение '+f for f in chunk}),LLMUsage('test',10,20)
    out,usage=fill_template(b.getvalue(),sample_consultation(),Limited(),on_usage=recorded.append)
    assert [len(c) for c in calls]==[8,8,4,4,1]
    assert calls.count(['Поле '+str(i) for i in range(8)])==1
    assert usage.input_tokens==45 and usage.output_tokens==2128
    assert len(recorded)==5
    texts=[p.text for p in Document(io.BytesIO(out)).paragraphs]
    for i in range(17):assert 'Значение Поле '+str(i) in texts


def test_unmarked_batches_preserve_absolute_ids_and_empty_sections():
    import json
    from app.services.uploaded_template_service import InferredTemplateValues
    d=Document()
    for i in range(20):d.add_paragraph('Раздел '+str(i))
    b=io.BytesIO();d.save(b);calls=[]
    class Parts:
        def _generate_structured(self,system,contents,schema,**kwargs):
            payload=json.loads(contents);keys=payload['allowed_keys'];calls.append(keys)
            if keys[0]=='p0':return InferredTemplateValues(fields=[]),LLMUsage('test',1,2)
            return InferredTemplateValues.model_validate({'values':{k:'Данные '+k for k in keys}}),LLMUsage('test',1,2)
    out,usage=fill_template(b.getvalue(),sample_consultation(),Parts())
    assert calls==[[f'p{i}' for i in range(a,min(a+8,20))] for a in (0,8,16)]
    paragraphs=Document(io.BytesIO(out)).paragraphs
    assert paragraphs[0].text=='Раздел 0'
    assert paragraphs[19].text=='Раздел 19\nДанные p19'
    assert usage.input_tokens==3 and usage.output_tokens==6


def test_single_field_limit_stops_and_accounts_for_failed_call():
    from app.core.errors import AIOutputLimitError
    d=Document();d.add_paragraph('{{Жалобы}}');b=io.BytesIO();d.save(b);recorded=[]
    class AlwaysLimited:
        def _generate_structured(self,*args,**kwargs):
            raise AIOutputLimitError('limit',LLMUsage('test',10,2048))
    with pytest.raises(AIResponseError,match='одно поле'):
        fill_template(b.getvalue(),sample_consultation(),AlwaysLimited(),on_usage=recorded.append)
    assert len(recorded)==2 and recorded[0].output_tokens==2048
    assert Document(io.BytesIO(b.getvalue())).paragraphs[0].text=='{{Жалобы}}'


def test_unmarked_rejects_other_batch_target():
    from app.services.uploaded_template_service import InferredTemplateValues
    d=Document()
    for i in range(10): d.add_paragraph('Жалобы:')
    b=io.BytesIO();d.save(b)
    class CrossBatch:
        def _generate_structured(self,*args,**kwargs):
            return InferredTemplateValues.model_validate({'values':{'p9':'x'}}),LLMUsage('test')
    with pytest.raises(AIResponseError,match='одно поле'):
        fill_template(b.getvalue(),sample_consultation(),CrossBatch())


def test_resume_keeps_completed_parts_and_invalidates_changed_data():
    import json
    from app.services.uploaded_template_service import _part_cache
    _part_cache.clear()
    d=Document()
    for i in range(17):d.add_paragraph('{{Поле '+str(i)+'}}')
    b=io.BytesIO();d.save(b);calls=[];usage=[]
    class Flaky:
        fail=True
        def _generate_structured(self,system,contents,schema,**kwargs):
            chunk=json.loads(contents)['fields'];calls.append(chunk)
            if chunk[0]=='Поле 8' and self.fail:
                self.fail=False
                raise AIResponseError('Соединение прервалось')
            return TemplateValues(values={f:'Кашель' for f in chunk}),LLMUsage('test',10,20)
    ai=Flaky();c=sample_consultation()
    with pytest.raises(AIResponseError,match='временно сохранены'):
        fill_template(b.getvalue(),c,ai,cache_namespace='doctor:consultation',on_usage=usage.append)
    out,total=fill_template(b.getvalue(),c,ai,cache_namespace='doctor:consultation',on_usage=usage.append)
    assert [x[0] for x in calls]==['Поле 0','Поле 8','Поле 8','Поле 16']
    assert total.input_tokens==20 and len(usage)==3
    c.dialogue_text='Другой диалог'
    fill_template(b.getvalue(),c,ai,cache_namespace='doctor:consultation')
    assert calls[-3][0]=='Поле 0'
    fill_template(b.getvalue(),c,ai,cache_namespace='other:consultation')
    assert calls[-3][0]=='Поле 0'
    _part_cache.clear()


def test_cache_expiration_and_busy_lock(monkeypatch):
    import app.services.uploaded_template_service as module
    module._part_cache.clear()
    clock=[0.0]
    monkeypatch.setattr(module.time,'monotonic',lambda:clock[0])
    first=module._cached_parts('key');first['results']['test']={1:'x'}
    assert module._cached_parts('key') is first
    clock[0]=1801
    assert module._cached_parts('key')['results']=={}
    module._part_cache.clear()


def test_malformed_batch_recovers_automatically_and_counts_every_request():
    import json
    from app.core.errors import AIStructuredOutputError
    d=Document()
    for i in range(9): d.add_paragraph('{{Поле '+str(i)+'}}')
    b=io.BytesIO();d.save(b);calls=[];recorded=[]
    class Malformed:
        def _generate_structured(self,system,contents,schema,**kwargs):
            fields=json.loads(contents)['fields'];calls.append(fields)
            if len(fields)>1 or len(calls)==16:
                raise AIStructuredOutputError('bad JSON',LLMUsage('test',10,20))
            return TemplateValues(values={fields[0]:'Не указано'}),LLMUsage('test',10,20)
    out,usage=fill_template(b.getvalue(),sample_consultation(),Malformed(),on_usage=recorded.append)
    assert len(calls)==17  # split the first batch, retry the final isolated field once
    assert len(recorded)==17 and usage.output_tokens==340
    assert all('Не указано' in p.text for p in Document(io.BytesIO(out)).paragraphs[:9])


def test_malformed_single_field_retry_is_bounded():
    from app.core.errors import AIStructuredOutputError
    d=Document();d.add_paragraph('{{Жалобы}}');b=io.BytesIO();d.save(b);recorded=[]
    class Broken:
        def _generate_structured(self,*args,**kwargs):
            raise AIStructuredOutputError('bad JSON',LLMUsage('test',10,20))
    with pytest.raises(AIResponseError,match='одно поле'):
        fill_template(b.getvalue(),sample_consultation(),Broken(),on_usage=recorded.append)
    assert len(recorded)==2


def test_empty_map_values_skip_headings_without_losing_filled_fields():
    from app.services.uploaded_template_service import InferredTemplateValues
    result=InferredTemplateValues.model_validate({'values':{'p0':'','p1':'  ','p2':'Кашель'}})
    assert [(f.paragraph_id,f.value) for f in result.fields]==[(2,'Кашель')]
    with pytest.raises(ValueError):
        InferredTemplateValues.model_validate({'values':{'invalid':''}})


def test_bare_paragraph_map_is_validated_without_changing_keys():
    from app.services.uploaded_template_service import InferredTemplateValues
    result=InferredTemplateValues.model_validate({'p12':'Кашель','p13':''})
    assert [(f.paragraph_id,f.value) for f in result.fields]==[(12,'Кашель')]
    with pytest.raises(ValueError): InferredTemplateValues.model_validate({'p12':123})


def test_empty_body_paragraphs_not_sent_as_fields():
    import json
    from app.services.uploaded_template_service import InferredTemplateValues
    d=Document();d.add_paragraph('');d.add_paragraph('Жалобы:');d.add_paragraph('')
    b=io.BytesIO();d.save(b)
    class Infer:
        def _generate_structured(self,system,contents,schema,**kwargs):
            data=json.loads(contents)
            assert data['allowed_keys']==['p1']
            return InferredTemplateValues.model_validate({'values':{'p1':'Кашель'}}),LLMUsage('test')
    out,_=fill_template(b.getvalue(),sample_consultation(),Infer())
    paragraphs=Document(io.BytesIO(out)).paragraphs
    assert paragraphs[0].text==paragraphs[2].text==''
    assert paragraphs[1].text=='Жалобы:\nКашель'


def test_gemini_schema_uses_explicit_fields_and_original_aliases():
    import json
    from types import SimpleNamespace
    from app.services.uploaded_template_service import gemini_template_schema
    ai = SimpleNamespace(provider_name='gemini')
    schema = gemini_template_schema(ai, ['Жалобы', 'Имя пациента'])
    assert 'additionalProperties' not in json.dumps(schema.model_json_schema())
    parsed = schema.model_validate({'values': {'Жалобы': 'Кашель', 'Имя пациента': 'Тест'}})
    assert parsed.model_dump(by_alias=True)['values']['Жалобы'] == 'Кашель'
    optional = gemini_template_schema(ai, ['p0', 'p1'], optional=True)
    assert optional.model_validate({'values': {'p1': 'Кашель'}}).model_dump(by_alias=True)['values'] == {'p0': '', 'p1': 'Кашель'}


def test_gemini_fills_large_form_in_one_request():
    import json
    from app.services.uploaded_template_service import InferredTemplateValues
    d = Document()
    for _ in range(82): d.add_paragraph('Жалобы:')
    b = io.BytesIO(); d.save(b)
    calls = []
    class Gemini:
        provider_name = 'gemini'
        def _generate_structured(self, system, contents, schema, **kwargs):
            payload = json.loads(contents); calls.append(payload)
            assert kwargs['max_output_tokens'] == 8192
            return InferredTemplateValues.model_validate({'values': {
                key: 'Кашель' for key in payload['allowed_keys']
            }}), LLMUsage('test')
    result, _ = fill_template(b.getvalue(), sample_consultation(), Gemini())
    assert len(calls) == 1
    assert len(calls[0]['allowed_keys']) == 82
    assert all('Кашель' in p.text for p in Document(io.BytesIO(result)).paragraphs[:82])


def test_gemini_daily_quota_is_not_retried():
    from types import SimpleNamespace
    from app.services.gemini_ai_service import GeminiAIService
    from app.services.uploaded_template_service import TemplateValues
    calls = []
    class QuotaError(Exception): code = 429
    def generate(**kwargs):
        calls.append(1)
        raise QuotaError('GenerateRequestsPerDayPerProjectPerModel-FreeTier')
    ai = GeminiAIService(client=SimpleNamespace(models=SimpleNamespace(generate_content=generate)), sleep=lambda _: None)
    with pytest.raises(AIResponseError, match='суточная квота'):
        ai._generate_structured('test', 'test', TemplateValues)
    assert len(calls) == 1
