// 找回密码网页（Spark Cloud）。只调同源的两条接口：
//   POST /api/v1/auth/password/forgot
//   POST /api/v1/auth/password/reset
// 邮箱、验证码、密码只放在请求体里：不进网址，不存 localStorage、sessionStorage、Cookie。
(function () {
  "use strict";

  var FORGOT_URL = "/api/v1/auth/password/forgot";
  var RESET_URL = "/api/v1/auth/password/reset";
  var MIN_LENGTH = 10; // 跟 cloud/accounts/passwords.py 的 MIN_LENGTH 一样；服务端仍是最终判断

  var TEXT = {
    forgotSent: "如果这个邮箱有账号，验证码已经发出，15 分钟内有效",
    resetDone: "密码已改好。所有设备上的登录都已失效，请用新密码重新登录",
    codeInvalid: "验证码无效",
    tooMany: "请求太多，请稍后再试",
    unavailable: "现在不能自助找回密码，请联系管理员",
    other: "出错了，请稍后再试",
    badEmail: "邮箱格式不对",
    needEmail: "请填邮箱",
    needFields: "请填邮箱、验证码和新密码",
    mismatch: "两次输入的新密码不一样",
    tooShort: "新密码至少 " + MIN_LENGTH + " 个字符",
    weak: "新密码不合要求：至少 " + MIN_LENGTH + " 个字符，不要太长",
    charset: "密码只收英文键盘的字符（字母、数字、符号）。刚才那个字符没收进去，请切到英文输入（ABC）再输。"
  };

  // 新密码只收可打印 ASCII（0x20–0x7E），跟 cloud/accounts/passwords.check_charset 一样；服务端仍是最终判断。
  // 混进别的字符：整段清空，不偷偷删字或转半角（会改掉密码本身）。
  var PRINTABLE_ASCII = /^[\x20-\x7e]*$/;

  function byId(id) { return document.getElementById(id); }

  function show(el, text, kind) {
    el.textContent = text;
    el.className = "status " + (kind || "");
  }

  // 把接口的回应换成一句中文。code 是接口回的 error.code，没有就是空串。
  function forgotMessage(status, code) {
    if (status === 202) { return { text: TEXT.forgotSent, ok: true }; }
    if (status === 400 && code === "bad_email") { return { text: TEXT.badEmail, ok: false }; }
    if (status === 429) { return { text: TEXT.tooMany, ok: false }; }
    if (status === 503 && code === "reset_unavailable") { return { text: TEXT.unavailable, ok: false }; }
    return { text: TEXT.other, ok: false };
  }

  // message 是接口回的 error.message（weak_password 时服务端写明了哪条不合要求）；没有才用固定文案。
  function resetMessage(status, code, message) {
    if (status === 200) { return { text: TEXT.resetDone, ok: true }; }
    if (status === 400 && code === "code_invalid") { return { text: TEXT.codeInvalid, ok: false }; }
    if (status === 400 && code === "weak_password") {
      return { text: message || TEXT.weak, ok: false };
    }
    if (status === 429) { return { text: TEXT.tooMany, ok: false }; }
    if (status === 503 && code === "reset_unavailable") { return { text: TEXT.unavailable, ok: false }; }
    return { text: TEXT.other, ok: false };
  }

  // 发一个 POST，返回 {status, code, message}。网络出错时 status 是 0。
  function post(url, body) {
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
      credentials: "omit",
      cache: "no-store",
      referrerPolicy: "no-referrer"
    }).then(function (resp) {
      return resp.json().then(function (data) {
        var code = data && data.error && typeof data.error.code === "string" ? data.error.code : "";
        var message = data && data.error && typeof data.error.message === "string" ? data.error.message : "";
        return { status: resp.status, code: code, message: message };
      }, function () {
        return { status: resp.status, code: "", message: "" };
      });
    }, function () {
      return { status: 0, code: "", message: "" };
    });
  }

  // 请求期间按钮不能点；结束后恢复。
  function submit(button, statusEl, url, body, toMessage, onDone) {
    button.disabled = true;
    show(statusEl, "请稍等…", "");
    post(url, body).then(function (r) {
      var m = toMessage(r.status, r.code, r.message);
      show(statusEl, m.text, m.ok ? "ok" : "error");
      if (onDone) { onDone(m.ok); }
    }).then(function () {
      button.disabled = false;
    }, function () {
      show(statusEl, TEXT.other, "error");
      button.disabled = false;
    });
  }

  var forgotForm = byId("forgot-form");
  var resetForm = byId("reset-form");
  var forgotStatus = byId("forgot-status");
  var resetStatus = byId("reset-status");

  // 输入时拦：中文输入法在拼字（isComposing）时先不管，拼完（compositionend）再查。
  ["reset-password", "reset-password2"].forEach(function (id) {
    var box = byId(id);
    function check(ev) {
      if (ev && ev.isComposing) { return; }
      if (!PRINTABLE_ASCII.test(box.value)) {
        box.value = "";
        show(resetStatus, TEXT.charset, "error");
      }
    }
    box.addEventListener("input", check);
    box.addEventListener("compositionend", function () { check(null); });
  });

  forgotForm.addEventListener("submit", function (ev) {
    ev.preventDefault();
    var email = byId("forgot-email").value.trim();
    if (!email) { show(forgotStatus, TEXT.needEmail, "error"); return; }
    submit(byId("forgot-button"), forgotStatus, FORGOT_URL, { email: email }, forgotMessage, function (ok) {
      // 第二步的邮箱顺手填上，收到信的人少打一遍
      if (ok && !byId("reset-email").value) { byId("reset-email").value = email; }
      if (ok) { byId("reset-code").focus(); }
    });
  });

  resetForm.addEventListener("submit", function (ev) {
    ev.preventDefault();
    var email = byId("reset-email").value.trim();
    var code = byId("reset-code").value.trim();
    var pw = byId("reset-password").value;
    var pw2 = byId("reset-password2").value;
    if (!email || !code || !pw) { show(resetStatus, TEXT.needFields, "error"); return; }
    if (!PRINTABLE_ASCII.test(pw) || !PRINTABLE_ASCII.test(pw2)) {
      byId("reset-password").value = "";
      byId("reset-password2").value = "";
      show(resetStatus, TEXT.charset, "error");
      return;
    }
    if (pw !== pw2) { show(resetStatus, TEXT.mismatch, "error"); return; }
    if (Array.from(pw.normalize("NFC")).length < MIN_LENGTH) { show(resetStatus, TEXT.tooShort, "error"); return; }
    submit(byId("reset-button"), resetStatus, RESET_URL,
      { email: email, code: code, new_password: pw }, resetMessage, function (ok) {
        if (ok) {
          byId("reset-code").value = "";
          byId("reset-password").value = "";
          byId("reset-password2").value = "";
        }
      });
  });
})();
