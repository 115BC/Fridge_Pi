/* 注册页：姓名/学号/寝室/楼宇/邮箱/验证码/密码 */
(function (w) {
  'use strict';
  const { post, get, toast, modal, esc } = w.Core;

  function render(app) {
    app.innerHTML = `<div class="login-wrap"><div class="login-card">
      <div class="login-logo">❄</div><h1>注册账号</h1>
      <p class="muted">任意邮箱验证码注册 · 学号登录</p>
      <form id="regForm">
        <label>姓名</label><input id="rName" required placeholder="真实姓名">
        <label>学号</label><input id="rSid" required pattern="[0-9A-Za-z_-]{4,32}" placeholder="如 202410001000">
        <label>寝室号</label><input id="rRoom" required placeholder="如 201">
        <label>楼宇</label><select id="rBuilding" required><option value="">加载中…</option></select>
        <label>邮箱</label><input id="rEmail" type="email" required placeholder="任意邮箱，如 you@example.com">
        <label>邮箱验证码</label>
        <div style="display:flex;gap:8px">
          <input id="rCode" required placeholder="6位验证码" style="flex:1">
          <button type="button" class="btn btn-primary btn-sm" id="rSend">发送验证码</button>
        </div>
        <label>登录密码</label><input id="rPw" type="password" required placeholder="${w.Core.PASSWORD_HINT}">
        <button class="btn btn-primary btn-block" type="submit">注 册</button>
        <button type="button" class="btn btn-ghost btn-block" id="rBack" style="margin-top:8px">返回登录</button>
      </form>
      <div class="login-tip">任意邮箱均可接收验证码；登录使用学号，姓名会显示在管理页面</div>
    </div></div>`;

    const $ = id => document.getElementById(id);
    $('rBack').onclick = () => w.App.goLogin();

    const buildingSel = $('rBuilding');
    get('/api/v1/buildings', false).then(d => {
      const list = (d.buildings || []).map(b => b.name).filter(Boolean);
      buildingSel.innerHTML = list.length
        ? '<option value="">请选择楼宇</option>' +
          list.map(n => `<option value="${esc(n)}">${esc(n)}</option>`).join('')
        : '<option value="">暂无楼宇，请联系宿管添加</option>';
    }).catch(() => { buildingSel.innerHTML = '<option value="">楼宇加载失败，请刷新</option>'; });

    let sendBusy = false;
    $('rSend').onclick = async () => {
      const email = $('rEmail').value.trim();
      if (!email) return toast('请先填邮箱');
      if (sendBusy) return;
      if (!await modal({ title: '确认发送', content: `将发送验证码到 ${email}，请确认邮箱无误。` })) return;
      sendBusy = true;
      const btn = $('rSend');
      btn.disabled = true;
      try {
        await post('/api/v1/email/send-code', { email, purpose: 'register' }, false);
        toast('验证码已发送，请查收邮件');
        let cooldown = 60;
        btn.textContent = cooldown + '秒后重发';
        const timer = setInterval(() => {
          if (--cooldown <= 0) {
            clearInterval(timer); btn.textContent = '发送验证码';
            btn.disabled = false; sendBusy = false;
          } else btn.textContent = cooldown + '秒后重发';
        }, 1000);
      } catch (e) {
        toast(e.message); btn.disabled = false; sendBusy = false;
      }
    };

    $('regForm').onsubmit = async e => {
      e.preventDefault();
      const btn = e.target.querySelector('[type=submit]');
      btn.disabled = true; btn.textContent = '注册中…';
      try {
        if (!w.Core.validPassword($('rPw').value)) throw new Error(w.Core.PASSWORD_HINT);
        if (!buildingSel.value) throw new Error('请选择楼宇');
        const r = await post('/api/v1/web/register', {
          name: $('rName').value.trim(), student_id: $('rSid').value.trim(),
          room: $('rRoom').value.trim(), building: buildingSel.value,
          email: $('rEmail').value.trim(), code: $('rCode').value.trim(),
          password: $('rPw').value
        }, false);
        w.Core.store.token = r.token; w.Core.store.role = r.role; w.Core.store.user = r.user;
        toast('注册成功');
        const pending = sessionStorage.getItem('fridge_kiosk_ticket');
        if (pending) { location.href = 'kiosk-login.html?ticket=' + encodeURIComponent(pending); return; }
        w.App.goHome();
      } catch (err) { toast(err.message); }
      finally { btn.disabled = false; btn.textContent = '注 册'; }
    };
  }

  w.RegisterView = { render };
})(window);
