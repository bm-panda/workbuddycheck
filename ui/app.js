(function () {
  'use strict';

  var token = new URLSearchParams(window.location.search).get('token') || '';

  var state = {
    accounts: [],
    hasFallback: false,
    credits: {},
    creditsLoading: false,
    creditsForcePending: false,
    creditRequest: 0,
    running: false,
    hasRun: false,
    runTimer: null,
    removeFile: null,
    removeButton: null,
    removeTimer: null,
    login: {
      active: false,
      state: '',
      authUrl: '',
      timer: null,
      closeTimer: null,
      polling: false
    },
    local: {
      targets: [],
      loading: false,
      busy: false,
      pending: null
    }
  };

  var MODE_LABELS = {
    auto: '签到 + 成长中心',
    growth: '仅成长中心',
    claim: '仅领取签到',
    all: '状态 + 领取',
    status: '仅查签到状态',
    doctor: '离线检查凭据'
  };

  function el(id) {
    return document.getElementById(id);
  }

  function show(target) {
    if (target) {
      target.hidden = false;
    }
  }

  function hide(target) {
    if (target) {
      target.hidden = true;
    }
  }

  function api(path, options) {
    options = options || {};
    var headers = {'X-WB-Token': token};
    var init = {
      method: options.method || 'GET',
      headers: headers,
      cache: 'no-store'
    };
    if (options.body !== undefined) {
      headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(options.body);
    }
    return fetch(path, init).then(function (response) {
      return response.text().then(function (text) {
        var data = {};
        if (text) {
          try {
            data = JSON.parse(text);
          } catch (e) {
            data = {error: text};
          }
        }
        if (!response.ok) {
          throw new Error(data.error || data.message ||
            ('请求失败（HTTP ' + response.status + '）'));
        }
        return data;
      });
    }, function () {
      throw new Error('无法连接本地服务');
    });
  }

  function showError(message) {
    var box = el('error');
    box.textContent = message || '';
    box.hidden = !message;
  }

  function clearError() {
    showError('');
  }

  function pad(number) {
    return number < 10 ? '0' + number : String(number);
  }

  function formatTime(seconds) {
    var date = new Date(seconds * 1000);
    if (isNaN(date.getTime())) {
      return '未知';
    }
    return date.getFullYear() + '-' + pad(date.getMonth() + 1) + '-' +
      pad(date.getDate()) + ' ' + pad(date.getHours()) + ':' +
      pad(date.getMinutes());
  }

  function maskUid(uid) {
    if (!uid) {
      return '';
    }
    if (uid.length <= 10) {
      return uid;
    }
    return uid.slice(0, 4) + '...' + uid.slice(-4);
  }

  function accountName(account) {
    if (account.nickname) {
      return account.nickname;
    }
    if (account.uid) {
      return account.uid.slice(0, 8) + (account.uid.length > 8 ? '...' : '');
    }
    return account.file || '未知账号';
  }

  function formatCredits(value) {
    if (typeof value !== 'number' || !isFinite(value)) {
      return '—';
    }
    var parts = String(value).split('.');
    parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ',');
    return parts.join('.');
  }

  function creditTone(value) {
    if (typeof value !== 'number' || !isFinite(value)) {
      return '';
    }
    if (value <= 0) {
      return 'tone-zero';
    }
    if (value < 1000) {
      return 'tone-low';
    }
    if (value < 5000) {
      return 'tone-mid';
    }
    if (value < 20000) {
      return 'tone-high';
    }
    return 'tone-max';
  }

  function creditView(account) {
    var result = state.credits[account.file];
    if (result) {
      if (result.ok) {
        if (result.unlimited) {
          return {
            value: '不限',
            cls: 'tone-high',
            title: result.message || ''
          };
        }
        return {
          value: formatCredits(result.credits),
          cls: creditTone(result.credits),
          title: result.message || ''
        };
      }
      if (result.expired) {
        return {
          value: '需重登',
          cls: 'warn',
          title: result.message || '登录状态已失效'
        };
      }
      return {
        value: '—',
        cls: 'muted',
        title: result.message || '积分查询失败'
      };
    }
    if (state.creditsLoading) {
      return {value: '…', cls: 'muted', title: '正在查询积分'};
    }
    return {value: '—', cls: 'muted', title: '尚未查询'};
  }

  function disarmRemove() {
    if (state.removeTimer) {
      clearTimeout(state.removeTimer);
      state.removeTimer = null;
    }
    if (state.removeButton) {
      state.removeButton.textContent = '移除';
      state.removeButton.classList.remove('danger');
    }
    state.removeFile = null;
    state.removeButton = null;
  }

  function renderAccounts() {
    var list = el('account-list');
    var count = state.accounts.length;
    list.innerHTML = '';
    el('account-count').textContent = count ?
      ('共 ' + count + ' 个账号') : '暂无账号';
    el('empty-state').hidden = count > 0;
    if (!count) {
      el('empty-text').textContent =
        '还没有保存账号，点击下方「添加账号」登录。';
      el('fallback-hint').hidden = !state.hasFallback;
    }

    state.accounts.forEach(function (account) {
      var row = document.createElement('div');
      row.className = 'account-item';

      var info = document.createElement('div');
      info.className = 'account-info';

      var name = document.createElement('div');
      name.className = 'account-name';
      name.textContent = accountName(account);
      name.title = name.textContent;
      info.appendChild(name);

      var parts = [];
      if (account.uid) {
        parts.push('uid ' + maskUid(account.uid));
      }
      if (account.expires_at) {
        var expired = account.expires_at * 1000 < Date.now();
        parts.push((expired ? '已过期 ' : '到期 ') +
          formatTime(account.expires_at));
      } else {
        parts.push('到期时间未知');
      }
      if (account.realm === 'global') {
        parts.push('国际版');
      }
      if (account.skip_tasks) {
        parts.push('已跳过');
      }
      var sub = document.createElement('div');
      sub.className = 'account-sub';
      sub.textContent = parts.join(' · ');
      sub.title = sub.textContent;
      info.appendChild(sub);

      if (account.error) {
        var err = document.createElement('div');
        err.className = 'account-err';
        err.textContent = account.error;
        info.appendChild(err);
      }

      var view = creditView(account);
      if (view.cls) {
        row.classList.add(view.cls);
      }
      var credit = document.createElement('div');
      credit.className = 'account-credit' + (view.cls ? ' ' + view.cls : '');
      credit.title = view.title;
      var creditValue = document.createElement('span');
      creditValue.className = 'credit-value';
      creditValue.textContent = view.value;
      credit.appendChild(creditValue);

      var remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'ghost tiny';
      remove.textContent = '移除';
      remove.disabled = state.running;
      remove.addEventListener('click', function () {
        handleRemove(account, remove);
      });

      row.appendChild(info);
      row.appendChild(credit);
      row.appendChild(remove);
      list.appendChild(row);
    });
    updateCreditsButton();
  }

  function updateCreditsButton() {
    var button = el('btn-credits');
    if (!button) {
      return;
    }
    button.disabled = state.running || state.creditsLoading ||
      !state.accounts.length;
    button.textContent = state.creditsLoading ? '查询中' : '刷新积分';
  }

  function loadAccounts(forceCredits) {
    disarmRemove();
    api('/api/accounts').then(function (data) {
      state.accounts = data.accounts || [];
      state.hasFallback = !!data.has_fallback;
      var kept = {};
      state.accounts.forEach(function (account) {
        if (state.credits[account.file]) {
          kept[account.file] = state.credits[account.file];
        }
      });
      state.credits = kept;
      renderAccounts();
      loadCredits(!!forceCredits);
    }).catch(function (e) {
      showError('读取账号列表失败：' + e.message);
      updateCreditsButton();
    });
  }

  function loadCredits(force) {
    if (!state.accounts.length) {
      state.credits = {};
      state.creditsLoading = false;
      state.creditsForcePending = false;
      renderAccounts();
      return;
    }
    if (state.running) {
      return;
    }
    if (state.creditsLoading) {
      if (force) {
        state.creditsForcePending = true;
      }
      return;
    }

    var requestId = ++state.creditRequest;
    state.creditsLoading = true;
    state.creditsForcePending = false;
    renderAccounts();
    var url = '/api/accounts/credits' + (force ? '?force=1' : '');
    api(url).then(function (data) {
      if (requestId !== state.creditRequest) {
        return;
      }
      state.credits = data.credits || {};
      state.creditsLoading = false;
      renderAccounts();
      if (state.creditsForcePending) {
        state.creditsForcePending = false;
        loadCredits(true);
      }
    }, function (e) {
      if (requestId !== state.creditRequest) {
        return;
      }
      state.creditsLoading = false;
      state.creditsForcePending = false;
      updateCreditsButton();
      showError('查询积分失败：' + e.message);
    });
  }

  function showLocalStatus(message, isError) {
    var box = isError ? el('local-error') : el('local-status');
    var other = isError ? el('local-status') : el('local-error');
    if (other) {
      other.textContent = '';
      other.hidden = true;
    }
    if (!box) {
      return;
    }
    box.textContent = message || '';
    box.hidden = !message;
  }

  function localCurrentText(target) {
    if (!target.exists) {
      return '未登录';
    }
    if (target.error) {
      return target.error;
    }
    var name = target.matched_name || target.nickname ||
      (target.uid ? target.uid.slice(0, 8) : '未知账号');
    if (target.uid) {
      return name + ' · uid ' + maskUid(target.uid);
    }
    return name;
  }

  function renderLocalTargets() {
    var list = el('local-list');
    if (!list) {
      return;
    }
    list.innerHTML = '';
    var targets = state.local.targets || [];
    if (!targets.length) {
      var empty = document.createElement('p');
      empty.className = 'hint center';
      empty.textContent = state.local.loading ? '正在读取本机登录…' :
        '未找到本机客户端';
      list.appendChild(empty);
      return;
    }

    targets.forEach(function (target) {
      var item = document.createElement('div');
      item.className = 'local-item';

      var head = document.createElement('div');
      head.className = 'local-head';
      var name = document.createElement('span');
      name.className = 'local-name';
      name.textContent = target.name;
      var run = document.createElement('span');
      run.className = 'local-run' + (target.running ? ' on' : '');
      run.textContent = target.running ? '运行中' : '未运行';
      head.appendChild(name);
      head.appendChild(run);

      var sub = document.createElement('div');
      sub.className = 'local-sub';
      sub.textContent = '当前：' + localCurrentText(target);
      sub.title = target.path || '';

      item.appendChild(head);
      item.appendChild(sub);

      if (target.exists && target.error) {
        var err = document.createElement('div');
        err.className = 'local-err';
        err.textContent = target.error;
        item.appendChild(err);
      }

      if (!target.error) {
        if (!target.exists) {
          var missing = document.createElement('div');
          missing.className = 'hint local-missing';
          missing.textContent = '当前未登录，可直接切换到下面任意已保存账号。';
          item.appendChild(missing);
        }

        var row = document.createElement('div');
        row.className = 'local-row';

        var select = document.createElement('select');
        select.className = 'select local-select';
        select.disabled = state.running || state.local.busy;
        state.accounts.forEach(function (account) {
          var option = document.createElement('option');
          option.value = account.file;
          option.textContent = accountName(account) +
            (account.file === target.matched_file ? '（当前）' : '');
          if (account.file === target.matched_file) {
            option.selected = true;
          }
          select.appendChild(option);
        });
        if (!state.accounts.length) {
          var none = document.createElement('option');
          none.value = '';
          none.textContent = '还没有已保存账号';
          select.appendChild(none);
        }

        var switchButton = document.createElement('button');
        switchButton.type = 'button';
        switchButton.className = 'primary tiny';
        switchButton.textContent = state.local.busy ? '处理中' : '切换';
        switchButton.disabled = state.running || state.local.busy ||
          !state.accounts.length;
        switchButton.addEventListener('click', function () {
          switchLocal(target, select.value);
        });

        row.appendChild(select);
        row.appendChild(switchButton);
        item.appendChild(row);

        var tools = document.createElement('div');
        tools.className = 'local-row local-tools';

        var importButton = document.createElement('button');
        importButton.type = 'button';
        importButton.className = 'ghost tiny';
        importButton.textContent = '导入本机账号';
        importButton.disabled = state.local.busy || !target.exists;
        importButton.addEventListener('click', function () {
          importLocal(target);
        });

        var restoreButton = document.createElement('button');
        restoreButton.type = 'button';
        restoreButton.className = 'ghost tiny';
        restoreButton.textContent = '回滚上次';
        restoreButton.disabled = state.local.busy || !target.backups;
        restoreButton.addEventListener('click', function () {
          restoreLocal(target);
        });

        var backupHint = document.createElement('span');
        backupHint.className = 'hint local-backup';
        backupHint.textContent = target.backups ?
          ('备份 ' + target.backups + ' 份') : '暂无备份';

        tools.appendChild(importButton);
        tools.appendChild(restoreButton);
        tools.appendChild(backupHint);
        item.appendChild(tools);
      }

      list.appendChild(item);
    });
  }

  function loadLocalTargets() {
    return api('/api/local/targets').then(function (data) {
      state.local.targets = data.targets || [];
      state.local.loading = false;
      renderLocalTargets();
    }, function (e) {
      state.local.loading = false;
      showLocalStatus('读取本机登录失败：' + e.message, true);
      renderLocalTargets();
    });
  }

  function openLocal() {
    if (state.running) {
      return;
    }
    clearError();
    showLocalStatus('', false);
    show(el('local-overlay'));
    state.local.loading = true;
    renderLocalTargets();
    loadLocalTargets();
  }

  function closeLocal() {
    closeLocalConfirm();
    hide(el('local-overlay'));
    showLocalStatus('', false);
  }

  function runLocalAction(path, body) {
    if (state.local.busy) {
      return;
    }
    state.local.busy = true;
    showLocalStatus('', false);
    renderLocalTargets();
    api(path, {method: 'POST', body: body}).then(function (res) {
      state.local.busy = false;
      showLocalStatus(res.message || '操作完成', false);
      loadLocalTargets();
      loadAccounts(true);
    }, function (e) {
      state.local.busy = false;
      showLocalStatus(e.message, true);
      renderLocalTargets();
    });
  }

  function askLocal(message, action) {
    state.local.pending = action;
    el('local-confirm-text').textContent = message;
    show(el('local-confirm'));
    showLocalStatus('', false);
  }

  function closeLocalConfirm() {
    state.local.pending = null;
    hide(el('local-confirm'));
  }

  function switchLocal(target, file) {
    if (!file) {
      return;
    }
    var account = null;
    state.accounts.forEach(function (item) {
      if (item.file === file) {
        account = item;
      }
    });
    var label = account ? accountName(account) : file;
    var message = '将本机「' + target.name + '」切换为「' + label +
      '」？当前登录会先备份，可在本机账号里回滚。';
    if (target.running) {
      message += ' 客户端运行中，切换后会自动重启。';
    }
    askLocal(message, function () {
      runLocalAction('/api/local/switch',
        {target: target.id, file: file, restart: true});
    });
  }

  function importLocal(target) {
    askLocal('把本机「' + target.name + '」当前的登录导入为可切换账号？' +
      '不会改变本机登录状态。', function () {
        runLocalAction('/api/local/import', {target: target.id});
      });
  }

  function restoreLocal(target) {
    askLocal('回滚本机「' + target.name + '」到上一次备份？' +
      '客户端运行中会自动重启生效。', function () {
        runLocalAction('/api/local/restore', {target: target.id});
      });
  }

  function handleRemove(account, button) {
    if (state.running) {
      return;
    }
    if (state.removeFile !== account.file) {
      disarmRemove();
      state.removeFile = account.file;
      state.removeButton = button;
      button.textContent = '确认移除';
      button.classList.add('danger');
      state.removeTimer = setTimeout(disarmRemove, 4000);
      return;
    }

    disarmRemove();
    api('/api/accounts/delete', {
      method: 'POST',
      body: {file: account.file}
    }).then(function () {
      clearError();
      return loadAccounts();
    }).catch(function (e) {
      showError('移除账号失败：' + e.message);
    });
  }

  function setRunningUI(running) {
    state.running = running;
    el('btn-local').disabled = running;
    el('btn-add').disabled = running;
    el('btn-run').disabled = running;
    el('mode').disabled = running;
    el('btn-run').textContent = running ? '正在执行' :
      (state.hasRun ? '再次运行' : '开始签到');
    var removeButtons = document.querySelectorAll('.account-item button');
    for (var i = 0; i < removeButtons.length; i++) {
      removeButtons[i].disabled = running;
    }
    updateCreditsButton();
    if (!el('local-overlay').hidden) {
      renderLocalTargets();
    }
  }

  function runItemState(item) {
    if (item.status === 'running') {
      return '执行中';
    }
    if (item.status === 'ok') {
      return '成功';
    }
    if (item.status === 'skipped') {
      return '跳过';
    }
    if (item.status === 'fail') {
      return '失败';
    }
    return '待执行';
  }

  function renderRun(data) {
    data = data || {};
    var statusBox = el('run-status');
    var items = data.items || [];
    var total = data.total || items.length;
    var doneCount = items.filter(function (item) {
      return item.status === 'ok' || item.status === 'skipped' ||
        item.status === 'fail';
    }).length;

    if (data.status === 'idle') {
      hide(statusBox);
      hide(el('run-summary'));
      return;
    }

    show(statusBox);
    var modeLabel = MODE_LABELS[data.mode] || data.mode || '';
    el('run-title').textContent = data.status === 'running' ?
      ('正在执行' + (modeLabel ? ' · ' + modeLabel : '')) : '执行完成';
    el('run-progress').textContent = total ?
      (doneCount + ' / ' + total) :
      (data.status === 'running' ? '准备中' : '');

    var runList = el('run-list');
    runList.innerHTML = '';
    items.forEach(function (item) {
      var row = document.createElement('div');
      row.className = 'run-item' + (item.status === 'fail' ? ' fail' : '');

      var name = document.createElement('span');
      name.className = 'run-name';
      name.textContent = item.name || ('账号 ' + item.index);
      name.title = name.textContent;

      var stateText = document.createElement('span');
      stateText.className = 'run-state';
      stateText.textContent = runItemState(item);

      var text = document.createElement('span');
      text.className = 'run-text';
      text.textContent = item.text || '';
      text.title = item.text || '';

      row.appendChild(name);
      row.appendChild(stateText);
      row.appendChild(text);
      runList.appendChild(row);
    });

    var summaryBox = el('run-summary');
    if (data.status === 'done') {
      var summary = data.error || '';
      if (!summary) {
        if (data.result === 'NO_AUTH' && data.report) {
          summary = data.report;
        } else {
          summary = data.summary || data.msg || data.report || '执行完成';
        }
      }
      summaryBox.textContent = summary;
      summaryBox.hidden = !summary;
    } else {
      summaryBox.textContent = '';
      summaryBox.hidden = true;
    }
  }

  function scheduleRunPoll() {
    if (state.runTimer) {
      clearTimeout(state.runTimer);
    }
    state.runTimer = setTimeout(function () {
      api('/api/run/status').then(function (data) {
        renderRun(data);
        if (data.status === 'running') {
          scheduleRunPoll();
        } else {
          state.runTimer = null;
          setRunningUI(false);
          loadAccounts(true);
        }
      }).catch(function (e) {
        showError('读取运行进度失败：' + e.message);
        scheduleRunPoll();
      });
    }, 1000);
  }

  function startRun() {
    if (state.running) {
      return;
    }
    clearError();
    api('/api/run/start', {
      method: 'POST',
      body: {mode: el('mode').value}
    }).then(function (data) {
      state.hasRun = true;
      setRunningUI(true);
      renderRun(data);
      scheduleRunPoll();
    }).catch(function (e) {
      showError('启动签到失败：' + e.message);
    });
  }

  function openLogin() {
    if (state.running) {
      return;
    }
    clearError();
    show(el('login-overlay'));
    startLogin();
  }

  function stopLoginPoll(keepActive) {
    var login = state.login;
    if (login.timer) {
      clearTimeout(login.timer);
      login.timer = null;
    }
    if (login.closeTimer) {
      clearTimeout(login.closeTimer);
      login.closeTimer = null;
    }
    login.polling = false;
    if (!keepActive) {
      login.active = false;
    }
  }

  function showLoginError(message) {
    var box = el('login-error-box');
    box.textContent = message || '';
    box.hidden = !message;
  }

  function startLogin() {
    stopLoginPoll(false);
    var login = state.login;
    login.active = true;
    login.state = '';
    login.authUrl = '';

    hide(el('login-error-box'));
    hide(el('login-link-row'));
    hide(el('btn-login-retry'));
    el('login-link').textContent = '';
    el('login-status').textContent = '正在打开浏览器…';

    api('/api/login/start', {method: 'POST', body: {}}).then(function (data) {
      if (!login.active) {
        return;
      }
      login.state = data.state || '';
      login.authUrl = data.authUrl || '';
      el('login-link').textContent = login.authUrl;
      el('login-link').title = login.authUrl;
      show(el('login-link-row'));
      if (data.opened === false) {
        el('login-status').textContent =
          '浏览器没有自动打开，请点击「在浏览器打开」';
      } else {
        el('login-status').textContent = '已打开浏览器，请完成登录';
      }
      scheduleLoginPoll();
    }).catch(function (e) {
      if (!login.active) {
        return;
      }
      el('login-status').textContent = '';
      showLoginError(e.message);
      show(el('btn-login-retry'));
    });
  }

  function scheduleLoginPoll() {
    var login = state.login;
    if (!login.active || !login.state) {
      return;
    }
    login.timer = setTimeout(pollLoginOnce, 2000);
  }

  function pollLoginOnce() {
    var login = state.login;
    if (!login.active || !login.state) {
      return;
    }
    if (login.polling) {
      scheduleLoginPoll();
      return;
    }
    login.polling = true;
    var currentState = login.state;
    api('/api/login/poll?state=' + encodeURIComponent(currentState)).then(function (res) {
      login.polling = false;
      if (!login.active || login.state !== currentState) {
        return;
      }

      if (res.status === 'ready') {
        stopLoginPoll(true);
        var account = res.account || {};
        var name = account.nickname || account.uid || '';
        el('login-status').textContent =
          (res.updated ? '已更新账号：' : '已添加账号：') + name;
        hide(el('login-error-box'));
        loadAccounts();
        login.closeTimer = setTimeout(function () {
          closeLogin(false);
        }, 1000);
        return;
      }

      if (res.status === 'expired' || res.status === 'invalid' ||
          res.status === 'error') {
        stopLoginPoll(true);
        hide(el('login-link-row'));
        el('login-status').textContent = '';
        showLoginError(res.message || (res.status === 'expired' ?
          '登录链接已过期，请重新打开。' :
          (res.status === 'invalid' ? '登录状态已失效，请重新打开登录页。' :
            '获取登录状态失败，请重试。')));
        show(el('btn-login-retry'));
        return;
      }

      el('login-status').textContent = res.warning ?
        '网络波动，继续等待登录' : '等待浏览器完成登录';
      scheduleLoginPoll();
    }).catch(function () {
      login.polling = false;
      if (!login.active || login.state !== currentState) {
        return;
      }
      el('login-status').textContent = '查询登录状态失败，正在重试';
      scheduleLoginPoll();
    });
  }

  function closeLogin(sendCancel) {
    var login = state.login;
    var previousState = login.state;
    stopLoginPoll(false);
    hide(el('login-overlay'));
    hide(el('login-link-row'));
    hide(el('btn-login-retry'));
    hide(el('login-error-box'));
    login.state = '';
    login.authUrl = '';

    if (sendCancel) {
      api('/api/login/cancel', {
        method: 'POST',
        body: {state: previousState}
      }).catch(function () {});
    }
  }

  function fallbackCopy(text, done) {
    try {
      var area = document.createElement('textarea');
      area.value = text;
      area.style.position = 'fixed';
      area.style.left = '-9999px';
      document.body.appendChild(area);
      area.select();
      var ok = document.execCommand('copy');
      document.body.removeChild(area);
      done(ok);
    } catch (e) {
      done(false);
    }
  }

  function copyText(text, done) {
    if (!text) {
      done(false);
      return;
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () {
        done(true);
      }, function () {
        fallbackCopy(text, done);
      });
      return;
    }
    fallbackCopy(text, done);
  }

  el('btn-add').addEventListener('click', openLogin);
  el('btn-run').addEventListener('click', startRun);
  el('btn-credits').addEventListener('click', function () {
    clearError();
    loadCredits(true);
  });

  el('btn-local').addEventListener('click', openLocal);
  el('btn-local-close').addEventListener('click', closeLocal);

  el('btn-confirm-ok').addEventListener('click', function () {
    var action = state.local.pending;
    closeLocalConfirm();
    if (action) {
      action();
    }
  });
  el('btn-confirm-cancel').addEventListener('click', closeLocalConfirm);

  el('local-overlay').addEventListener('click', function (event) {
    if (event.target === el('local-overlay')) {
      closeLocal();
    }
  });

  el('btn-login-cancel').addEventListener('click', function () {
    closeLogin(true);
  });

  el('btn-login-retry').addEventListener('click', startLogin);

  el('btn-copy').addEventListener('click', function () {
    var login = state.login;
    copyText(login.authUrl, function (ok) {
      if (!login.active) {
        return;
      }
      if (ok) {
        el('login-status').textContent = '登录链接已复制';
        setTimeout(function () {
          if (login.active) {
            el('login-status').textContent = '已打开浏览器，请完成登录';
          }
        }, 1500);
      } else {
        el('login-status').textContent = '复制失败，请手动选择链接复制';
      }
    });
  });

  el('btn-open').addEventListener('click', function () {
    api('/api/login/open', {
      method: 'POST',
      body: {state: state.login.state}
    }).then(function () {
      el('login-status').textContent = '已在浏览器打开，请完成登录';
    }, function (e) {
      showLoginError(e.message);
    });
  });

  document.addEventListener('keydown', function (event) {
    if (event.key !== 'Escape') {
      return;
    }
    if (!el('local-overlay').hidden) {
      event.preventDefault();
      closeLocal();
      return;
    }
    if (!el('login-overlay').hidden) {
      event.preventDefault();
      closeLogin(true);
    }
  });

  loadAccounts();
})();