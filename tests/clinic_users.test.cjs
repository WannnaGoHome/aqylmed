const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const source = fs.readFileSync('app/static/app.js','utf8');
const section = source.slice(source.indexOf('  async function usersTab()'),source.indexOf('  async function catalogTab()'));
test('owner selection creates in the selected clinic and hands out that clinic URL',async()=>{
  const nodes=[],calls=[];
  const h=(tag,props,...children)=>{
    const n={tag,...props,children:children.flat(Infinity),value:props?.value||'',replaceChildren(...c){this.children=c;}};
    if(tag==='select')n.value=n.children[0]?.value||'';
    nodes.push(n);return n;
  };
  const api=async(path,options)=>{
    calls.push([path,options]);
    if(path==='/admin/users'&&!options)return [];
    if(path==='/catalog/specialties')return [];
    if(path==='/admin/system')return {email_verification_required:false};
    if(path==='/admin/clinics')return {clinics:[{slug:'clinic-one',name:'Clinic One'}]};
    if(path==='/admin/clinics/clinic-one/users')return {user:{email:'doctor@example.kz'},clinic:{name:'Clinic One'},login_url:'https://one.example.kz/#/login'};
    throw new Error('Unexpected endpoint '+path);
  };
  const context=vm.createContext({h,api,capabilities:{enabled:true},userClinic:'__local__',state:{locale:'ru'},rawText:x=>x,tr:x=>x,toast(){},draw(){},fmtDate:x=>x,location:{origin:'https://main.example.kz'}});
  vm.runInContext(section,context);await context.usersTab();
  const select=nodes.find(n=>n['aria-label']==='Клиника пользователя');
  select.value='clinic-one';select.onchange();
  nodes.find(n=>n.tag==='input'&&n.autocomplete==='username').value='doctor@example.kz';
  nodes.find(n=>n.tag==='input'&&n.type==='text'&&!n.autocomplete).value='Doctor';
  const password=nodes.find(n=>n.tag==='input'&&n.type==='password');password.value='Password1234';
  await nodes.find(n=>n.tag==='form').onsubmit({preventDefault(){}});
  const post=calls.find(([_,o])=>o?.method==='POST');
  assert.equal(post[0],'/admin/clinics/clinic-one/users');
  assert.equal(post[1].body.role,'doctor');
  assert.equal('specialty_id' in post[1].body,false);
  const credentials=nodes.find(n=>n['aria-label']==='Данные для входа').value;
  assert.ok(credentials.includes('https://one.example.kz/#/login'));
  assert.ok(!credentials.includes('main.example.kz'));
  assert.equal(password.value,'');
});
