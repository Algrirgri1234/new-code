(function () {
  var msg = document.getElementById("msg");
  function tryLogin() {
    var m = /[#&]k=([A-Za-z0-9_-]+)/.exec(location.hash || "");
    if (!m) return;
    msg.textContent = "جاري الدخول…";
    fetch("/login", {method: "POST", headers: {"Content-Type": "application/json"},
                     body: JSON.stringify({k: m[1]}), credentials: "same-origin"})
      .then(function (r) {
        if (r.status === 204) {
          history.replaceState(null, "", "/");      // the secret leaves the address bar
          location.reload();
        } else if (r.status === 429) {
          msg.textContent = "محاولات كثيرة. جرّب بعد ربع ساعة.";
        } else {
          msg.textContent = "الرابط غلط أو قديم. اطلب رابط جديد من السيرفر: bash engine.sh dashboard-link";
        }
      })
      .catch(function () { msg.textContent = "ما قدرت أوصل للسيرفر. جرّب مرة ثانية."; });
  }
  window.addEventListener("hashchange", tryLogin);
  tryLogin();
})();
