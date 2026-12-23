import React, { useEffect } from 'react';

export default function App() {
  useEffect(() => { document.title = "登录"; }, []);
  return (
    <main>
      <style>{"*{box-sizing:border-box}img{max-width:100%;height:auto}main{max-width:960px;margin:0 auto;width:100%}@media (max-width:640px){main{padding:12px}h1{font-size:24px}}"}</style>
  <div id="0" style={{display:"flex",flexDirection:"column"}}>
    <p id="0-0">{"欢迎回来"}</p>
    <input id="0-1" placeholder="账号" aria-label="账号"/>
    <input id="0-2" placeholder="密码" aria-label="密码"/>
    <button id="0-3">{"记住我"}</button>
    <a id="0-4" href="#">{"忘记密码"}</a>
    <button id="0-5">{"登录"}</button>
    <div id="0-6" style={{display:"flex",flexDirection:"row"}}>
      <button id="0-6-0">{"微信"}</button>
      <button id="0-6-1">{"扫码"}</button>
    </div>
  </div>
    </main>
  );
}

