// Голосовой ввод в поля сессии: запись с микрофона или файл -> транскрибатор на ПК -> текст в поле.
(function () {
  var root = document.querySelector('[data-voice-session]');
  if (!root) return;
  var sid = root.getAttribute('data-voice-session');
  var canRecord = !!(window.isSecureContext && navigator.mediaDevices &&
                     navigator.mediaDevices.getUserMedia && window.MediaRecorder);

  function box(field) { return document.querySelector('.voice[data-field="' + field + '"]'); }
  function area(field) { return document.querySelector('textarea[name="' + field + '"]'); }
  function say(field, text, warn) {
    var b = box(field); if (!b) return;
    var st = b.querySelector('.voice-status');
    st.textContent = text; st.classList.toggle('warn-text', !!warn);
  }

  function appendText(field, text) {
    var ta = area(field); if (!ta || !text) return;
    var cur = ta.value.replace(/\s+$/, '');
    if (cur.slice(-text.length) === text) return;  // уже вставлено
    ta.value = cur ? cur + '\n' + text : text;
    ta.dispatchEvent(new Event('input'));
  }

  function poll(note) {
    var delay = note.status === 'queued' && note.error ? 15000 : 3000;
    setTimeout(function () {
      fetch('/voice/' + note.id, {headers: {Accept: 'application/json'}})
        .then(function (r) { return r.json(); })
        .then(track)
        .catch(function () { poll(note); });
    }, delay);
  }

  function track(note) {
    if (note.status === 'done') {
      appendText(note.field, note.text);
      say(note.field, 'Текст добавлен в поле и уже сохранён.');
    } else if (note.status === 'error') {
      say(note.field, 'Не удалось расшифровать: ' + note.error, true);
    } else {
      say(note.field, note.error ? 'Ждёт компьютер с транскрибатором — текст появится, когда он включится.'
                                 : 'Расшифровывается…');
      poll(note);
    }
  }

  function upload(field, blob, name) {
    var fd = new FormData();
    fd.append('field', field);
    fd.append('audio', blob, name);
    say(field, 'Отправляю запись…');
    fetch('/sessions/' + sid + '/voice', {method: 'POST', body: fd, headers: {Accept: 'application/json'}})
      .then(function (r) {
        if (!r.ok) return r.json().then(function (e) { throw new Error(e.detail || r.status); });
        return r.json();
      })
      .then(track)
      .catch(function (e) { say(field, 'Запись не отправилась: ' + e.message, true); });
  }

  var active = null;  // {field, rec, stream, chunks, button}

  function stop() {
    if (active) active.rec.stop();
  }

  function start(field, button) {
    navigator.mediaDevices.getUserMedia({audio: true}).then(function (stream) {
      var rec = new MediaRecorder(stream);
      var chunks = [];
      rec.ondataavailable = function (e) { if (e.data.size) chunks.push(e.data); };
      rec.onstop = function () {
        stream.getTracks().forEach(function (t) { t.stop(); });
        button.classList.remove('rec'); button.textContent = '🎤 Надиктовать';
        var type = rec.mimeType || 'audio/webm';
        var ext = type.indexOf('mp4') >= 0 ? '.m4a' : type.indexOf('ogg') >= 0 ? '.ogg' : '.webm';
        active = null;
        if (chunks.length) upload(field, new Blob(chunks, {type: type}), 'voice' + ext);
      };
      rec.start();
      active = {field: field, rec: rec};
      button.classList.add('rec'); button.textContent = '■ Остановить';
      say(field, 'Идёт запись. Нажмите «Остановить», когда закончите.');
    }).catch(function (e) {
      say(field, 'Нет доступа к микрофону: ' + e.message + '. Разрешите микрофон для сайта или загрузите запись файлом.', true);
    });
  }

  document.querySelectorAll('.voice').forEach(function (b) {
    var field = b.getAttribute('data-field');
    var mic = b.querySelector('.voice-mic');
    var file = b.querySelector('input[type=file]');
    if (canRecord) {
      mic.hidden = false;
      mic.addEventListener('click', function () {
        if (active && active.field === field) return stop();
        if (active) stop();
        start(field, mic);
      });
    }
    file.addEventListener('change', function () {
      if (file.files.length) upload(field, file.files[0], file.files[0].name);
      file.value = '';
    });
  });
  if (!canRecord) {
    var hint = document.getElementById('voice-hint');
    if (hint) hint.hidden = false;
  }

  (window.PENDING_VOICE || []).forEach(track);
})();
