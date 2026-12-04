/* 忘记密码：邮箱验证码重置 */
(function (w) {
  'use strict';
  const { post, toast, modal } = w.Core;

  function render(app) {
    app.innerHTML = `<div class="login-wrap"><div class="login-card">
      <div class="login-logo">🔑</div><h1>重置密码</h1>
      <p class="muted">通过注册邮箱验证码重置登录密码</p>
      <form id="resetForm">
        <label>邮箱</label><input id="fEmail" type="email" required placeholder="注册时填写的邮箱">
        <label>验证码</label>
        <div style="display:flex;gap:8px">
          <input id="fCode" required placeholder="6位验证码" style="flex:1">
          <button type="button" class="btn btn-primary btn-sm" id="fSend">发送验证码</button>
        </div>
        <label>新密码</label><input id="fPw" type="password" required placeholder="${w.Core.PASSWORD_HINT}">
        <button class="btn btn-primary btn-block" type="submit">重置密码</button>
        <button type="button" class="btn btn-ghost btn-block" id="fBack" style="margin-top:8px">返回登录</button>
      </form>
    </div></div>`;
    const $ = id => document.getElementById(id);
    $('fBack').onclick = () => w.App.goLogin();
    let sendBusy = false;
    $('fSend').onclick = async () => {
      const email = $('fEmail').value.trim();
      if (!email) return toast('请先填邮箱');
      if (sendBusy) return;
      if (!await modal({ title: '确认发送', content: `将发送验证码到 ${email}，请确认邮箱无误。` })) return;
      sendBusy = true;
      const btn = $('fSend');
      btn.disabled = true;
      try {
        await post('/api/v1/email/send-code', { email, purpose: 'reset' }, false);
        toast('验证码已发送');
        let cd = 60;
        btn.textContent = cd + '秒后重发';
        const t = setInterval(() => {
          if (--cd <= 0) {
            clearInterval(t); btn.textContent = '发送验证码';
            btn.disabled = false; sendBusy = false;
          } else btn.textContent = cd + '秒后重发';
        }, 1000);
      } catch (e) {
        toast(e.message); btn.disabled = false; sendBusy = false;
      }
    };
    $('resetForm').onsubmit = async e => {
      e.preventDefault();
      try {
        if (!w.Core.validPassword($('fPw').value)) throw new Error(w.Core.PASSWORD_HINT);
        await post('/api/v1/web/reset-password', {
          email: $('fEmail').value.trim(), code: $('fCode').value.trim(),
          new_password: $('fPw').value
        }, false);
        toast('密码已重置，请登录'); w.App.goLogin();
      } catch (err) { toast(err.message); }
    };
  }
  w.ForgotView = { render };
})(window);
