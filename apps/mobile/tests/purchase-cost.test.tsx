import React from 'react';
import {afterEach, expect, it, vi} from 'vitest';
import {cleanup, fireEvent, render, screen, waitFor} from '@testing-library/react';
import {MobileApi, ApiError} from '../src/api';
import {fetchPurchaseCost} from '../src/purchaseCostApi';
import {PurchaseCostPanel, CardHobbyAccount} from '../src/PurchaseCost.tsx';
afterEach(cleanup);
const mock = (fn: (...args:any[])=>any) => ({request:vi.fn(fn)}) as unknown as MobileApi;

it.each([false, true])('shows the final title hint without confirmation (fallback: %s)', async fallback => {
 const hint = '购买记录标题中的完整流水号相符，但缺少完整的平行版本名称。请核对实卡与版本。原成本未修改。';
 const initialReason = '首次搜索未确认';
 const changed = vi.fn();
 let submissions = 0;
 const api = mock(async path => {
  if (path.endsWith('/search-plan')) {
   return {status:'ready', keywords:['first'], fallback_keywords:fallback ? ['fallback'] : []};
  }
  if (path.endsWith('/search')) return {orders:[], complete:true};
  if (path.endsWith('/search-result')) {
   return {status:'unmatched', candidates:[], rejected:[],
    reason:++submissions === 1 && fallback ? initialReason : hint};
  }
  return null;
 });
 render(<PurchaseCostPanel api={api} itemId="one" onChanged={changed}/>);
 fireEvent.click(screen.getByText('获取卡淘成本'));
 await screen.findByText(hint);
 expect(submissions).toBe(fallback ? 2 : 1);
 expect(screen.queryByText(initialReason)).toBeNull();
 expect(screen.queryByRole('radio')).toBeNull();
 expect(screen.queryByRole('button',{name:'确认所选商品并录入成本'})).toBeNull();
 expect(changed).not.toHaveBeenCalled();
});
it('queries with refresh and extended timeout', async()=>{
 const api=mock((path)=>Promise.resolve(path.endsWith('search-plan')?{status:'ready',keywords:['card']} : path.endsWith('/search')?{orders:[],complete:true}:{status:'not_found',candidates:[],reason:'未找到'}));
 expect((await fetchPurchaseCost(api,'one')).status).toBe('not_found');
 expect(api.request).toHaveBeenLastCalledWith('/v1/purchase-cost/items/one/search-result',expect.objectContaining({body:JSON.stringify({orders:[],complete:true,refresh:true})}),false,180000);
});
it('shows query failure and resumes after login', async()=>{
 let fail=true; const api=mock((path)=>{if(path.endsWith('/audit'))return Promise.resolve(null);if(path.endsWith('/candidates'))return Promise.resolve({candidates:[],reason:''});if(path.endsWith('/login')){fail=false;return Promise.resolve({});}if(path.endsWith('search-plan'))return Promise.resolve({status:'ready',keywords:['card']});if(path.endsWith('/search'))return fail?Promise.reject(new ApiError(409,'请绑定','LOGIN_REQUIRED')):Promise.resolve({orders:[],complete:true});return Promise.resolve({status:'not_found',candidates:[],reason:'未找到'});});
 render(<PurchaseCostPanel api={api} itemId="one" onChanged={()=>{}}/>); fireEvent.click(screen.getByText('获取卡淘成本'));
 await screen.findByText('登录并绑定卡淘账号'); fireEvent.change(screen.getByLabelText('卡淘用户名 / 手机号'),{target:{value:'user'}});fireEvent.change(screen.getByLabelText('卡淘密码'),{target:{value:'pass'}});fireEvent.click(screen.getByText('登录、保存并继续获取成本'));await screen.findByText('未找到');
});
it('saves a manual zero price', async()=>{const api=mock(()=>Promise.resolve(null));render(<PurchaseCostPanel api={api} itemId="one" onChanged={()=>{}}/>);fireEvent.change(screen.getByLabelText('购入价格'),{target:{value:'0'}});fireEvent.change(screen.getByLabelText('币种'),{target:{value:'CNY'}});fireEvent.click(screen.getByText('保存人工价格'));await waitFor(()=>expect(api.request).toHaveBeenCalledWith('/v1/portfolio/items/one',expect.objectContaining({body:JSON.stringify({purchase_price:0,purchase_currency:'CNY'})}),false,180000));});
it('ignores forged SMS messages', async()=>{const api=mock(()=>Promise.resolve({captcha_url:'https://cms.cardhobby.com.cn/checkcode/index',sms_sent:false,retry_after_seconds:0}));render(<CardHobbyAccount api={api} verification onConnected={()=>{}}/>);fireEvent.click(await screen.findByText('获取短信验证码'));const frame=screen.getByTitle('卡淘官方滑块验证') as HTMLIFrameElement;window.dispatchEvent(new MessageEvent('message',{origin:'https://evil.test',source:frame.contentWindow,data:'checkcode'}));window.dispatchEvent(new MessageEvent('message',{origin:'https://cms.cardhobby.com.cn',source:window,data:'checkcode'}));expect(api.request).toHaveBeenCalledTimes(1);window.dispatchEvent(new MessageEvent('message',{origin:'https://cms.cardhobby.com.cn',source:frame.contentWindow,data:'checkcode'}));await waitFor(()=>expect(api.request).toHaveBeenCalledTimes(2));});
const candidate=(id:string,automatic=true)=>({unit_id:id,evidence_hash:'hash-'+id,order_id:'order-'+id,ordered_at:'2026-10-01',seller:'卖家',status:'paid',item_id:id,unit_index:0,title:'商品'+id,image_urls:[],source_url:'https://cardhobby.com.cn/order',card_price:'10',shipping:'2',total_cost:'12',currency:'CNY',confidence:'1',reasons:[],missing:[],automatic});
it('requires explicit eligible candidate selection before recording',async()=>{const changed=vi.fn(),one=candidate('a'),two=candidate('b'),blocked=candidate('c',false);const api=mock(path=>Promise.resolve(path.endsWith('/audit')?null:{}));render(<PurchaseCostPanel api={api} itemId="one" onChanged={changed} initialResult={{status:'needs_confirmation',reason:'选择订单',candidates:[one,two,blocked],rejected:[]}}/>);expect(screen.getAllByRole('radio')).toHaveLength(2);expect((screen.getByText('确认所选商品并录入成本') as HTMLButtonElement).disabled).toBe(true);fireEvent.click(screen.getAllByRole('radio')[1]);fireEvent.click(screen.getByText('确认所选商品并录入成本'));await screen.findByText('购入成本已录入');expect(changed).toHaveBeenCalledOnce();expect(api.request).toHaveBeenCalledWith('/v1/purchase-cost/items/one/confirm',expect.objectContaining({body:JSON.stringify({unit_id:'b',evidence_hash:'hash-b',refresh:true})}),false,180000);});
it('keeps original and fallback orders with refresh',async()=>{let searches=0,resolves=0;const api=mock(path=>Promise.resolve(path.endsWith('search-plan')?{status:'ready',keywords:['first'],fallback_keywords:['fallback']}:path.endsWith('/search')?{orders:[{external_order_id:++searches===1?'first':'second'}],complete:true}:{status:++resolves===1?'unmatched':'recorded',candidates:[],rejected:[],reason:''}));expect((await fetchPurchaseCost(api,'one')).status).toBe('recorded');expect(api.request).toHaveBeenLastCalledWith('/v1/purchase-cost/items/one/search-result',expect.objectContaining({body:JSON.stringify({orders:[{external_order_id:'first'},{external_order_id:'second'}],complete:true,refresh:true})}),false,180000);});
it('shows failed query and enables retry without changing ledger',async()=>{const changed=vi.fn();const api=mock(path=>path.endsWith('search-plan')?Promise.reject(new Error('连接失败')):Promise.resolve(null));render(<PurchaseCostPanel api={api} itemId="one" onChanged={changed}/>);fireEvent.click(screen.getByText('获取卡淘成本'));await screen.findByText('连接失败');expect(changed).not.toHaveBeenCalled();expect((screen.getByText('获取卡淘成本') as HTMLButtonElement).disabled).toBe(false);});
it('prefills existing price and currency without accepting unsafe snapshot links',async()=>{const one={...candidate('a'),source_url:'javascript:alert(1)',image_urls:['data:text/html,unsafe']};const api=mock(path=>Promise.resolve(path.endsWith('/detail')?{item:{purchase_price:25,purchase_currency:'USD'}}:null));render(<PurchaseCostPanel api={api} itemId="one" onChanged={()=>{}} initialResult={{status:'recorded',recorded:one,candidates:[],rejected:[],reason:''}}/>);await waitFor(()=>expect((screen.getByLabelText('购入价格') as HTMLInputElement).value).toBe('25'));expect((screen.getByLabelText('币种') as HTMLSelectElement).value).toBe('USD');expect(screen.getByText('查看来源订单').getAttribute('href')).toBeNull();expect(screen.getByAltText('订单商品快照').getAttribute('src')).toBeNull();});
it('preserves concurrent existing costs in bulk at the server write boundary',async()=>{
 const api=mock(path=>Promise.resolve(path.endsWith('search-plan')?{status:'ready',keywords:['first']}:path.endsWith('/search')?{orders:[],complete:true}:{status:'skipped',reason:'已有成本保留',candidates:[],rejected:[]}));
 await fetchPurchaseCost(api,'one',undefined,{refresh:false});
 expect(api.request).toHaveBeenLastCalledWith('/v1/purchase-cost/items/one/search-result',expect.objectContaining({body:JSON.stringify({orders:[],complete:true,refresh:false})}),false,180000);
});
