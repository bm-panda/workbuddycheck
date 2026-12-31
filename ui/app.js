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
    runLoggedStart: false,
    runLoggedDone: false,
    runSeen: {},
    lastRunPollError: '',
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
      shared: null,
      loading: false,
      busy: false,
      pending: null
    },
    backup: {
      mode: '',
      busy: false,
      returnFocus: null
    },
    terminal: {
      lines: [],
      autoScroll: true,
      maxLines: 500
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

  function nowClock() {
    var date = new Date();
    return pad(date.getHours()) + ':' + pad(date.getMinutes()) + ':' +
      pad(date.getSeconds());
  }

  function log(level, message) {
    if (!message) {
      return;
    }
    var box = el('terminal-log');
    if (!box) {
      return;
    }
    level = level || 'info';
    var tag = {'info': 'INFO', 'ok': 'OK', 'warn': 'WARN', 'error': 'ERR'}[level] || 'INFO';
    var text = String(message);
    var clock = nowClock();
    var line = document.createElement('div');
    line.className = 'term-line term-' + level;
    var timeEl = document.createElement('span');
    timeEl.className = 'term-time';
    timeEl.textContent = '[' + clock + ']';
    var levelEl = document.createElement('span');
    levelEl.className = 'term-level';
    levelEl.textContent = tag;
    var textEl = document.createElement('span');
    textEl.className = 'term-text';
    textEl.textContent = text;
    line.appendChild(timeEl);
    line.appendChild(levelEl);
    line.appendChild(textEl);
    box.appendChild(line);
    state.terminal.lines.push({time: clock, level: level, text: text});
    if (state.terminal.lines.length > state.terminal.maxLines) {
      state.terminal.lines.shift();
    }
    while (box.children.length > state.terminal.maxLines) {
      box.removeChild(box.firstChild);
    }
    var count = el('term-count');
    if (count) {
      count.textContent = state.terminal.lines.length + ' 行';
    }
    if (state.terminal.autoScroll) {
      box.scrollTop = box.scrollHeight;
    }
  }

  function clearTerminal() {
    var box = el('terminal-log');
    if (box) {
      box.innerHTML = '';
    }
    state.terminal.lines = [];
    state.terminal.autoScroll = true;
    var bottom = el('btn-term-bottom');
    if (bottom) {
      bottom.hidden = true;
    }
    var count = el('term-count');
    if (count) {
      count.textContent = '0 行';
    }
    log('info', '日志已清空');
  }

  function copyTerminal() {
    var text = state.terminal.lines.map(function (item) {
      var tag = {'info': 'INFO', 'ok': 'OK', 'warn': 'WARN', 'error': 'ERR'}[item.level] || 'INFO';
      return '[' + item.time + '] ' + tag + ' ' + item.text;
    }).join('\n');
    copyText(text, function (ok) {
      log(ok ? 'ok' : 'error', ok ? '日志已复制' : '复制失败，请手动选择日志复制');
    });
  }

  function creditSignature(result) {
    if (!result) {
      return 'none';
    }
    if (result.ok) {
      return 'ok:' + (result.unlimited ? 'unlimited' : result.credits) +
        ':' + (result.error_kind || '');
    }
    return 'err:' + (result.expired ? 'expired' : '') +
      ':' + (result.error_kind || '') +
      ':' + (result.http_status || 0) +
      ':' + (result.code || 0);
  }

  function creditLogLevel(result) {
    return (result.expired || result.error_kind === 'auth') ? 'error' : 'warn';
  }

  function logCreditResults(force, prev, next) {
    state.accounts.forEach(function (account) {
      var result = next[account.file];
      if (!result) {
        return;
      }
      var name = accountName(account);
      var signature = creditSignature(result);
      var previous = creditSignature(prev[account.file]);
      if (force) {
        if (result.ok) {
          log('ok', '积分：' + name + ' → ' +
            (result.unlimited ? '不限' : formatCredits(result.credits)));
        } else {
          log(creditLogLevel(result),
            '积分：' + name + ' · ' + (result.message || '查询失败'));
        }
      } else if (signature !== previous && !result.ok) {
        log(creditLogLevel(result),
          '积分状态变化：' + name + ' · ' + (result.message || '查询失败'));
      }
    });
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

  function formatShortTime(seconds) {
    var date = new Date(seconds * 1000);
    if (isNaN(date.getTime())) {
      return '未知';
    }
    var prefix = date.getFullYear() === new Date().getFullYear() ? '' :
      date.getFullYear() + '-';
    return prefix + pad(date.getMonth() + 1) + '-' + pad(date.getDate()) +
      ' ' + pad(date.getHours()) + ':' + pad(date.getMinutes());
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
      var kind = result.error_kind || '';
      var title = result.message || '积分查询失败';
      if (result.expired || kind === 'auth') {
        return {value: '需重登', cls: 'warn', title: title};
      }
      if (kind === 'permission') {
        return {value: '权限受限', cls: 'issue', title: title};
      }
      if (kind === 'expired') {
        return {value: '已过期', cls: 'issue', title: title};
      }
      if (kind === 'auth_pending') {
        return {value: '待确认', cls: 'issue', title: title};
      }
      if (kind === 'busy') {
        return {value: '刷新中', cls: 'muted', title: title};
      }
      if (kind === 'network') {
        return {value: '网络异常', cls: 'muted', title: title};
      }
      if (kind === 'rate_limit') {
        return {value: '限流', cls: 'muted', title: title};
      }
      if (kind === 'server') {
        return {value: '服务异常', cls: 'muted', title: title};
      }
      if (kind === 'local') {
        return {value: '读取失败', cls: 'muted', title: title};
      }
      return {value: '—', cls: 'muted', title: title};
    }
    if (state.creditsLoading) {
      return {value: '…', cls: 'muted', title: '正在查询积分'};
    }
    return {value: '—', cls: 'muted', title: '尚未查询'};
  }

  function creditErrorNote(account) {
    var result = state.credits[account.file];
    if (!result || result.ok) {
      return null;
    }
    var message = result.message || '积分查询失败';
    var kind = result.error_kind || (result.expired ? 'auth' : '');
    var level = (result.expired || kind === 'auth' || kind === 'permission' ||
      kind === 'auth_pending' || kind === 'expired') ? 'urgent' : 'muted';
    return {text: message, level: level, title: message};
  }

  function formatQuotaDuration(leftSeconds) {
    var s = Math.floor(Number(leftSeconds || 0));
    if (s <= 0) {
      return '';
    }
    if (s < 60) {
      return '不到1分钟';
    }
    if (s < 3600) {
      return Math.floor(s / 60) + '分钟';
    }
    var h = Math.floor(s / 3600);
    var m = Math.floor((s % 3600) / 60);
    if (s < 86400) {
      return h + '小时' + (m ? m + '分' : '');
    }
    return Math.floor(s / 86400) + '天' + (h % 24 ? (h % 24) + '小时' : '');
  }

  function modelQuotaViews(account) {
    var result = state.credits[account.file];
    if (!result || !result.model_quotas || !result.model_quotas.length) {
      return [];
    }
    var now = Date.now() / 1000;
    var out = [];
    var seen = {};
    result.model_quotas.forEach(function (q) {
      if (!q || q.status !== 'exhausted') {
        return;
      }
      var model = String(q.model || '').trim();
      if (!model || seen[model]) {
        return;
      }
      var at = Number(q.reset_at || 0);
      var leftEx = at - now;
      if (at && leftEx <= 0) {
        return;
      }
      seen[model] = true;
      var text = model + ' 额度已用完';
      if (at) {
        text += '，' + formatShortTime(at) + ' 恢复' +
          (leftEx > 0 ? '（剩 ' + formatQuotaDuration(leftEx) + '）' : '');
      }
      var title = model + ' 模型额度已用完';
      if (at) {
        title += '\n恢复时间：' + formatTime(at);
      }
      out.push({text: text, level: 'urgent', title: title});
    });
    return out;
  }

  function quotaErrorNote(account) {
    var result = state.credits[account.file];
    if (!result || result.ok) {
      return null;
    }
    if (result.model_quota_ok !== false) {
      return null;
    }
    if (result.model_quota_error_kind !== 'rate_limit') {
      return null;
    }
    var msg = result.model_quota_message || '模型额度查询受限，请稍后重试';
    return {text: msg, level: 'muted', title: msg};
  }

  function expiryState(account) {
    var result = state.credits[account.file];
    if (!result || !result.ok || result.unlimited) {
      return null;
    }
    if (typeof result.credits === 'number' && result.credits <= 0) {
      return null;
    }
    if (!result.expiry_known) {
      return {
        level: 'muted',
        text: '积分到期时间暂无法获取',
        compact: '',
        title: '暂时无法获取积分到期时间'
      };
    }
    var at = Number(result.expiring_at || 0);
    if (!at) {
      return {
        level: 'muted',
        text: '无到期积分',
        compact: '',
        title: '当前没有将要到期的积分'
      };
    }
    var now = Date.now() / 1000;
    var left = at - now;
    var creditsText = formatCredits(Number(result.expiring_credits || 0));
    var shortTime = formatShortTime(at);
    var fullTime = formatTime(at);
    if (left <= 0) {
      return {
        level: 'urgent',
        text: '⚠ 积分已到期：' + shortTime + '（' + creditsText + ' 积分）',
        compact: '已到期 ' + shortTime,
        title: '积分到期时间：' + fullTime
      };
    }
    if (left > 365 * 86400) {
      return {
        level: 'muted',
        text: '积分长期有效',
        compact: '',
        title: '最近到期时间：' + fullTime + '（' + creditsText + ' 积分）'
      };
    }
    var days = Math.max(1, Math.ceil(left / 86400));
    if (left <= 3 * 86400) {
      return {
        level: 'urgent',
        text: '⚠ 积分即将到期：' + shortTime + '（' + creditsText + ' 积分，剩 ' + days + ' 天）',
        compact: '即将到期 ' + shortTime + '（' + creditsText + ' 积分，剩 ' + days + ' 天）',
        title: '积分到期时间：' + fullTime
      };
    }
    if (left <= 7 * 86400) {
      return {
        level: 'soon',
        text: '⚠ 积分即将到期：' + shortTime + '（' + creditsText + ' 积分，剩 ' + days + ' 天）',
        compact: '即将到期 ' + shortTime + '（' + creditsText + ' 积分，剩 ' + days + ' 天）',
        title: '积分到期时间：' + fullTime
      };
    }
    return {
      level: 'normal',
      text: '积分最近到期：' + shortTime + '（' + creditsText + ' 积分）',
      compact: '最近到期 ' + shortTime + '（' + creditsText + ' 积分）',
      title: '积分到期时间：' + fullTime
    };
  }

  function expiryOptionLabel(account) {
    var result = state.credits[account.file];
    if (!result || !result.ok || result.unlimited || !result.expiry_known) {
      return '';
    }
    var at = Number(result.expiring_at || 0);
    if (!at) {
      return '';
    }
    var now = Date.now() / 1000;
    if (at <= now || at - now > 365 * 86400) {
      return '';
    }
    var label = formatShortTime(at).split(' ')[0];
    return at - now <= 7 * 86400 ? '⚠ ' + label : label;
  }

  function renderLocalNearestExpiry() {
    var box = el('local-expiry');
    if (!box) {
      return;
    }
    var now = Date.now() / 1000;
    var best = null;
    state.accounts.forEach(function (account) {
      var result = state.credits[account.file];
      if (!result || !result.ok || result.unlimited || !result.expiry_known) {
        return;
      }
      if (typeof result.credits === 'number' && result.credits <= 0) {
        return;
      }
      var at = Number(result.expiring_at || 0);
      if (!at || at <= now) {
        return;
      }
      if (!best || at < best.at) {
        best = {account: account, result: result, at: at};
      }
    });
    if (!best || best.at - now > 365 * 86400) {
      box.hidden = true;
      box.textContent = '';
      syncLocalMeta();
      return;
    }
    var creditsText = formatCredits(Number(best.result.expiring_credits || 0));
    var urgent = best.at - now <= 7 * 86400;
    box.textContent = '积分最近到期：' + accountName(best.account) + ' · ' +
      formatShortTime(best.at) + ' · ' + creditsText + ' 积分';
    box.title = '最近到期账号：' + accountName(best.account) + '（' +
      formatTime(best.at) + ' 到期，' + creditsText + ' 积分' +
      (urgent ? '，建议优先使用' : '') + '）';
    box.className = 'local-chip' + (urgent ? ' warn' : '');
    box.hidden = false;
    syncLocalMeta();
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
        '还没有保存账号，点击上方「添加账号」登录。';
      el('fallback-hint').hidden = !state.hasFallback;
    }

    state.accounts.forEach(function (account) {
      var row = document.createElement('div');
      row.className = 'account-item';

      var main = document.createElement('div');
      main.className = 'account-main';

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
      if (account.realm === 'global') {
        parts.push('国际版');
      }
      if (account.skip_tasks) {
        parts.push('已跳过');
      }
      if (account.multi_device) {
        parts.push('多设备');
      }
      var sub = document.createElement('div');
      sub.className = 'account-sub';
      sub.textContent = parts.join(' · ');
      sub.title = sub.textContent;
      info.appendChild(sub);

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

      var flag = document.createElement('button');
      flag.type = 'button';
      flag.className = 'ghost tiny';
      flag.textContent = account.multi_device ? '取消多设备' : '多设备';
      flag.title = account.multi_device ?
        '已标记为多设备账号：脚本只同步本机令牌、不主动续期；点击取消标记' :
        '标记为多设备账号：脚本只同步本机令牌、不主动续期，避免与其他设备互相顶掉登录';
      flag.disabled = state.running || state.local.busy || state.backup.busy;
      flag.addEventListener('click', function () {
        toggleMultiDevice(account);
      });

      var remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'ghost tiny';
      remove.textContent = '移除';
      remove.disabled = state.running || state.local.busy || state.backup.busy;
      remove.addEventListener('click', function () {
        handleRemove(account, remove);
      });

      main.appendChild(info);
      main.appendChild(credit);
      main.appendChild(flag);
      main.appendChild(remove);
      row.appendChild(main);

      var quotaViews = modelQuotaViews(account);
      quotaViews.forEach(function (qv) {
        var qEl = document.createElement('div');
        qEl.className = 'account-details account-quota ' + qv.level;
        qEl.textContent = qv.text;
        qEl.title = qv.title;
        row.appendChild(qEl);
      });

      var quotaNote = quotaErrorNote(account);
      if (quotaNote) {
        var quotaNoteEl = document.createElement('div');
        quotaNoteEl.className = 'account-details ' + quotaNote.level;
        quotaNoteEl.textContent = quotaNote.text;
        quotaNoteEl.title = quotaNote.title;
        row.appendChild(quotaNoteEl);
      }

      var expiry = expiryState(account);
      if (expiry) {
        var expiryEl = document.createElement('div');
        expiryEl.className = 'account-details ' + expiry.level;
        expiryEl.textContent = expiry.text;
        expiryEl.title = expiry.title || expiry.text;
        row.appendChild(expiryEl);
      }

      var creditNote = creditErrorNote(account);
      if (creditNote) {
        var noteEl = document.createElement('div');
        noteEl.className = 'account-details ' + creditNote.level;
        noteEl.textContent = creditNote.text;
        noteEl.title = creditNote.title;
        row.appendChild(noteEl);
      }

      if (account.error) {
        var err = document.createElement('div');
        err.className = 'account-details account-err';
        err.textContent = account.error;
        row.appendChild(err);
      }

      list.appendChild(row);
    });
    renderLocalNearestExpiry();
    updateCreditsButton();
  }

  function updateCreditsButton() {
    var button = el('btn-credits');
    if (!button) {
      return;
    }
    button.disabled = state.running || state.local.busy ||
      state.creditsLoading || !state.accounts.length;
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
      log('error', '读取账号列表失败：' + e.message);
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
    if (state.running || state.local.busy) {
      return;
    }
    if (state.creditsLoading && !force) {
      state.creditsForcePending = true;
      return;
    }

    var requestId = ++state.creditRequest;
    var previous = state.credits;
    state.creditsLoading = true;
    state.creditsForcePending = false;
    renderAccounts();
    var url = '/api/accounts/credits' + (force ? '?force=1' : '');
    api(url).then(function (data) {
      if (requestId !== state.creditRequest) {
        return;
      }
      var next = data.credits || {};
      state.credits = next;
      state.creditsLoading = false;
      renderAccounts();
      logCreditResults(!!force, previous, next);
      if (el('local-overlay') && !el('local-overlay').hidden) {
        renderLocalTargets();
      }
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
      log('error', '查询积分失败：' + e.message);
    });
  }

  function renderLocalShared() {
    var box = el('local-shared');
    if (!box) {
      return;
    }
    var shared = state.local.shared;
    if (!shared) {
      box.hidden = true;
      box.textContent = '';
      syncLocalMeta();
      return;
    }
    var wb = shared.workbuddy_sessions || 0;
    var cb = shared.codebuddy_conversations || 0;
    var mem = shared.memory_lines || 0;
    box.textContent = '对话 ' + wb + '/' + cb + ' · 记忆 ' + mem + ' 行';
    box.title = '已共享：WorkBuddy 对话 ' + wb + ' 条、WorkBuddy Code 对话 ' +
      cb + ' 条、记忆 ' + mem + ' 行';
    box.hidden = false;
    syncLocalMeta();
  }

  function syncLocalMeta() {
    var meta = el('local-meta');
    if (!meta) {
      return;
    }
    var shared = el('local-shared');
    var expiry = el('local-expiry');
    meta.hidden = !((shared && !shared.hidden) || (expiry && !expiry.hidden));
  }

  function localCurrentShort(target) {
    if (!target.exists) {
      return {text: '未登录', missing: true};
    }
    if (target.error) {
      return {text: '', missing: false};
    }
    var name = target.matched_name || target.nickname ||
      (target.uid ? target.uid.slice(0, 8) : '未知账号');
    return {text: '当前 ' + name, missing: false};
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
      var title = document.createElement('div');
      title.className = 'local-title';

      var name = document.createElement('span');
      name.className = 'local-name';
      name.textContent = target.name;
      title.appendChild(name);

      if (target.running) {
        var run = document.createElement('span');
        run.className = 'local-run';
        run.textContent = '运行中';
        title.appendChild(run);
      }

      var current = localCurrentShort(target);
      var currentEl = document.createElement('span');
      currentEl.className = 'local-current' + (current.missing ? ' missing' : '');
      currentEl.textContent = current.text;
      currentEl.title = [target.nickname, target.uid, target.path].filter(Boolean).join(' · ');
      if (current.text) {
        title.appendChild(currentEl);
      }
      head.appendChild(title);

      if (!target.error) {
        var tools = document.createElement('div');
        tools.className = 'local-tools';

        var importButton = document.createElement('button');
        importButton.type = 'button';
        importButton.className = 'local-tool';
        importButton.textContent = '导入当前';
        importButton.title = '把本机当前登录导入为可切换账号';
        importButton.disabled = state.local.busy || !target.exists;
        importButton.addEventListener('click', function () {
          importLocal(target);
        });

        var restoreButton = document.createElement('button');
        restoreButton.type = 'button';
        restoreButton.className = 'local-tool';
        restoreButton.textContent = '回滚';
        restoreButton.title = target.backups ?
          ('回滚到上次备份（共 ' + target.backups + ' 份备份）') : '暂无备份';
        restoreButton.disabled = state.local.busy || !target.backups;
        restoreButton.addEventListener('click', function () {
          restoreLocal(target);
        });

        tools.appendChild(importButton);
        if (target.id === 'codebuddy-desktop') {
          var repairButton = document.createElement('button');
          repairButton.type = 'button';
          repairButton.className = 'local-tool';
          repairButton.textContent = '修复会话';
          repairButton.title = '把 WorkBuddy Code 历史会话归属改回当前实际登录账号';
          repairButton.disabled = state.local.busy || !target.uid;
          repairButton.addEventListener('click', function () {
            repairLocalConversations(target);
          });
          tools.appendChild(repairButton);
        }
        tools.appendChild(restoreButton);
        head.appendChild(tools);
      }
      item.appendChild(head);

      if (target.exists && target.error) {
        var err = document.createElement('div');
        err.className = 'local-err';
        err.textContent = target.error;
        item.appendChild(err);
      }

      if (!target.error) {
        var row = document.createElement('div');
        row.className = 'local-row';

        var select = document.createElement('select');
        select.className = 'select local-select';
        select.disabled = state.running || state.local.busy;
        state.accounts.forEach(function (account) {
          var option = document.createElement('option');
          option.value = account.file;
          var expiryLabel = expiryOptionLabel(account);
          option.textContent = accountName(account) +
            (account.file === target.matched_file ? '（当前）' : '') +
            (expiryLabel ? ' · ' + expiryLabel : '');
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
        switchButton.className = 'primary tiny local-switch';
        switchButton.textContent = state.local.busy ? '处理中' : '切换';
        switchButton.disabled = state.running || state.local.busy ||
          !state.accounts.length;
        switchButton.addEventListener('click', function () {
          switchLocal(target, select.value);
        });

        row.appendChild(select);
        row.appendChild(switchButton);
        item.appendChild(row);
      }

      list.appendChild(item);
    });
  }

  function loadLocalTargets() {
    return api('/api/local/targets').then(function (data) {
      state.local.targets = data.targets || [];
      state.local.shared = data.shared || null;
      state.local.loading = false;
      renderLocalTargets();
      renderLocalShared();
      renderLocalNearestExpiry();
      return data;
    }, function (e) {
      state.local.loading = false;
      log('error', '读取本机登录失败：' + e.message);
      renderLocalTargets();
      renderLocalShared();
      return null;
    });
  }

  function restoreFocus(target) {
    if (target && typeof target.focus === 'function' &&
        document.contains(target)) {
      target.focus();
    }
  }

  function openLocal() {
    if (state.running || state.local.busy) {
      return;
    }
    state.local.returnFocus = document.activeElement;
    show(el('local-overlay'));
    state.local.loading = true;
    state.local.shared = null;
    renderLocalTargets();
    renderLocalShared();
    renderLocalNearestExpiry();
    loadLocalTargets();
    var first = el('local-list').querySelector('select, button');
    (first || el('btn-local-close')).focus();
  }

  function closeLocal() {
    closeLocalConfirm();
    hide(el('local-overlay'));
    restoreFocus(state.local.returnFocus);
    state.local.returnFocus = null;
  }

  function runLocalAction(path, body, label) {
    if (state.local.busy) {
      return;
    }
    state.local.busy = true;
    closeLocal();
    syncMainControls();
    log('info', (label || '本机操作') + '：开始执行…');
    api(path, {method: 'POST', body: body}).then(function (res) {
      state.local.busy = false;
      syncMainControls();
      log('ok', (label || '本机操作') + '：' + (res.message || '操作完成'));
      loadLocalTargets().then(function (data) {
        if (!data || !data.shared) {
          return;
        }
        var shared = data.shared;
        log('info', '共享状态：对话 ' + (shared.workbuddy_sessions || 0) + '/' +
          (shared.codebuddy_conversations || 0) + ' · 记忆 ' +
          (shared.memory_lines || 0) + ' 行');
      });
      loadAccounts(true);
    }, function (e) {
      state.local.busy = false;
      syncMainControls();
      log('error', (label || '本机操作') + '失败：' + e.message);
      renderLocalTargets();
    });
  }

  function askLocal(message, action) {
    state.local.pending = action;
    el('local-confirm-text').textContent = message;
    show(el('local-confirm'));
    el('btn-confirm-ok').focus();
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
    var message;
    var actionLabel;
    if (target.product === 'codebuddy') {
      actionLabel = '切换 WorkBuddy Code（CLI / 桌面端）';
      message = 'WorkBuddy Code 的 CLI 与桌面端将一起切换为「' + label +
        '」，并先备份当前登录与数据。';
    } else {
      actionLabel = '切换 ' + target.name;
      message = '将「' + target.name + '」切换为「' + label +
        '」，并先备份当前登录与数据。';
    }
    if (target.running) {
      message += ' 客户端会自动重启。';
    }
    askLocal(message, function () {
      runLocalAction('/api/local/switch',
        {target: target.id, file: file, restart: true}, actionLabel);
    });
  }

  function importLocal(target) {
    askLocal('把当前本机登录导入为可切换账号？不会改变登录状态。',
      function () {
        runLocalAction('/api/local/import', {target: target.id},
          '导入 ' + target.name + ' 当前登录');
      });
  }

  function repairLocalConversations(target) {
    askLocal('把 WorkBuddy Code 历史会话的归属改回当前实际登录账号？只改本地归属，不删除会话。',
      function () {
        runLocalAction('/api/local/repair-conversations', {},
          '修复 ' + target.name + ' 会话归属');
      });
  }

  function restoreLocal(target) {
    askLocal('回滚「' + target.name + '」到上次备份？登录、会话与记忆会一起还原。',
      function () {
        runLocalAction('/api/local/restore', {target: target.id},
          '回滚 ' + target.name);
      });
  }

  function toggleMultiDevice(account) {
    if (state.running || state.local.busy || state.backup.busy) {
      return;
    }
    var next = !account.multi_device;
    api('/api/accounts/flag', {
      method: 'POST',
      body: {file: account.file, key: 'multi_device', value: next}
    }).then(function () {
      log('ok', (next ? '已标记为多设备账号：' : '已取消多设备标记：') +
        accountName(account));
      return loadAccounts();
    }).catch(function (e) {
      log('error', '设置多设备标记失败：' + e.message);
    });
  }

  function openBackup(mode) {
    if (state.running || state.local.busy || state.backup.busy) {
      return;
    }
    state.backup.mode = mode;
    state.backup.returnFocus = document.activeElement;
    el('backup-title').textContent = mode === 'export' ? '导出账号' : '导入账号';
    el('backup-subtitle').textContent = mode === 'export' ?
      '把全部账号加密导出为一个备份文件，可在另一台电脑导入。' :
      '选择之前导出的备份文件，输入当时设置的密码导入账号（同账号会覆盖）。';
    el('backup-path-row').hidden = mode === 'export';
    el('backup-hint').textContent = mode === 'export' ?
      '导出文件保存在账号目录旁的 backups 文件夹；密码不会保存，忘记无法恢复。' :
      '请填写备份文件的完整路径（例如账号目录旁 backups 文件夹里的 .wbk 文件）。';
    el('backup-password').value = '';
    el('backup-path').value = '';
    el('btn-backup-ok').textContent = mode === 'export' ? '导出' : '导入';
    el('btn-backup-ok').disabled = false;
    show(el('backup-overlay'));
    (mode === 'export' ? el('backup-password') : el('backup-path')).focus();
  }

  function closeBackup() {
    hide(el('backup-overlay'));
    restoreFocus(state.backup.returnFocus);
    state.backup.returnFocus = null;
    state.backup.mode = '';
  }

  function submitBackup() {
    if (state.backup.busy) {
      return;
    }
    var mode = state.backup.mode;
    var password = el('backup-password').value;
    var path = el('backup-path').value.trim();
    if (!password || password.length < 4) {
      log('warn', '备份密码至少需要 4 个字符');
      el('backup-password').focus();
      return;
    }
    if (mode === 'import' && !path) {
      log('warn', '请填写备份文件路径');
      el('backup-path').focus();
      return;
    }
    state.backup.busy = true;
    el('btn-backup-ok').disabled = true;
    syncMainControls();
    var request = mode === 'export' ?
      api('/api/accounts/export', {method: 'POST', body: {password: password}}) :
      api('/api/accounts/import', {
        method: 'POST', body: {password: password, path: path}
      });
    request.then(function (res) {
      state.backup.busy = false;
      el('btn-backup-ok').disabled = false;
      syncMainControls();
      if (mode === 'export') {
        log('ok', '已导出 ' + res.count + ' 个账号：' + res.path);
      } else {
        log('ok', '已导入账号：新增 ' + res.added + ' 个，更新 ' + res.updated +
          ' 个' + (res.skipped ? '，跳过无效 ' + res.skipped + ' 个' : ''));
        state.credits = {};
        loadAccounts(true);
      }
      closeBackup();
    }, function (e) {
      state.backup.busy = false;
      el('btn-backup-ok').disabled = false;
      syncMainControls();
      log('error', (mode === 'export' ? '导出账号失败：' : '导入账号失败：') + e.message);
    });
  }

  function handleRemove(account, button) {
    if (state.running || state.local.busy) {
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
      log('ok', '已移除账号：' + accountName(account));
      return loadAccounts();
    }).catch(function (e) {
      log('error', '移除账号失败：' + e.message);
    });
  }

  function syncMainControls() {
    var locked = state.running || state.local.busy || state.backup.busy;
    el('btn-local').disabled = locked;
    el('btn-add').disabled = locked;
    el('btn-run').disabled = locked;
    el('btn-export').disabled = locked;
    el('btn-import').disabled = locked;
    el('mode').disabled = locked;
    el('btn-run').textContent = state.running ? '正在执行' :
      (state.hasRun ? '再次运行' : '开始签到');
    var removeButtons = document.querySelectorAll('.account-item button');
    for (var i = 0; i < removeButtons.length; i++) {
      removeButtons[i].disabled = locked;
    }
    updateCreditsButton();
    var dot = el('term-dot');
    if (dot) {
      dot.classList.toggle('active', !!locked);
    }
    if (!el('local-overlay').hidden) {
      renderLocalTargets();
    }
  }

  function setRunningUI(running) {
    state.running = running;
    syncMainControls();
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
    if (data.status === 'idle') {
      return;
    }
    if (data.status === 'running' && !state.runLoggedStart) {
      state.runLoggedStart = true;
      log('info', '开始签到：' + (MODE_LABELS[data.mode] || data.mode || ''));
    }
    (data.items || []).forEach(function (item) {
      var key = String(item.index) + ':' + String(item.status);
      if (state.runSeen[key]) {
        return;
      }
      state.runSeen[key] = true;
      var name = item.name || ('账号 ' + item.index);
      if (item.status === 'running') {
        log('info', '执行中：' + name);
      } else if (item.status === 'ok' || item.status === 'skipped' ||
                 item.status === 'fail') {
        var level = item.status === 'fail' ? 'error' :
          (item.status === 'skipped' ? 'warn' : 'ok');
        log(level, name + ' · ' + runItemState(item) +
          (item.text ? '：' + item.text : ''));
      }
    });
    if (data.status === 'done' && !state.runLoggedDone) {
      state.runLoggedDone = true;
      var summary = data.error || '';
      if (!summary) {
        if (data.result === 'NO_AUTH' && data.report) {
          summary = data.report;
        } else {
          summary = data.summary || data.msg || data.report || '执行完成';
        }
      }
      log(data.error || data.result === 'NO_AUTH' ? 'error' : 'info', summary);
    }
  }

  function scheduleRunPoll() {
    if (state.runTimer) {
      clearTimeout(state.runTimer);
    }
    state.runTimer = setTimeout(function () {
      api('/api/run/status').then(function (data) {
        state.lastRunPollError = '';
        renderRun(data);
        if (data.status === 'running') {
          scheduleRunPoll();
        } else {
          state.runTimer = null;
          setRunningUI(false);
          loadAccounts(true);
        }
      }).catch(function (e) {
        var message = '读取运行进度失败：' + e.message;
        if (message !== state.lastRunPollError) {
          state.lastRunPollError = message;
          log('error', message);
        }
        scheduleRunPoll();
      });
    }, 1000);
  }

  function startRun() {
    if (state.running || state.local.busy) {
      return;
    }
    state.runLoggedStart = false;
    state.runLoggedDone = false;
    state.runSeen = {};
    state.lastRunPollError = '';
    api('/api/run/start', {
      method: 'POST',
      body: {mode: el('mode').value}
    }).then(function (data) {
      state.hasRun = true;
      setRunningUI(true);
      renderRun(data);
      scheduleRunPoll();
    }).catch(function (e) {
      log('error', '启动签到失败：' + e.message);
    });
  }

  function openLogin() {
    if (state.running || state.local.busy) {
      return;
    }
    state.login.returnFocus = document.activeElement;
    show(el('login-overlay'));
    el('btn-login-cancel').focus();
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

  function startLogin() {
    stopLoginPoll(false);
    var login = state.login;
    login.active = true;
    login.state = '';
    login.authUrl = '';
    login.warnedNetwork = false;
    login.warnedFluctuation = false;

    hide(el('login-link-row'));
    el('login-link').textContent = '';
    log('info', '添加账号：正在打开浏览器…');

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
        log('warn', '浏览器没有自动打开，请点击「在浏览器打开」或复制链接');
      } else {
        log('info', '已打开浏览器，请完成登录');
      }
      scheduleLoginPoll();
    }).catch(function (e) {
      if (!login.active) {
        return;
      }
      log('error', '获取登录链接失败：' + e.message);
      closeLogin(false);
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
        log('ok', (res.updated ? '已更新账号：' : '已添加账号：') + name);
        state.credits = {};
        closeLogin(false);
        loadAccounts(true);
        return;
      }

      if (res.status === 'expired' || res.status === 'invalid' ||
          res.status === 'error') {
        stopLoginPoll(true);
        log('error', res.message || (res.status === 'expired' ?
          '登录链接已过期，请重新打开。' :
          (res.status === 'invalid' ? '登录状态已失效，请重新打开登录页。' :
            '获取登录状态失败，请重试。')));
        closeLogin(false);
        return;
      }

      if (res.warning && !login.warnedFluctuation) {
        login.warnedFluctuation = true;
        log('warn', '网络波动，继续等待登录');
      }
      scheduleLoginPoll();
    }).catch(function () {
      login.polling = false;
      if (!login.active || login.state !== currentState) {
        return;
      }
      if (!login.warnedNetwork) {
        login.warnedNetwork = true;
        log('warn', '查询登录状态失败，正在重试');
      }
      scheduleLoginPoll();
    });
  }

  function closeLogin(sendCancel, keepPolling) {
    var login = state.login;
    var previousState = login.state;
    stopLoginPoll(!!keepPolling);
    hide(el('login-overlay'));
    hide(el('login-link-row'));
    if (!keepPolling) {
      login.state = '';
      login.authUrl = '';
    }

    if (sendCancel) {
      api('/api/login/cancel', {
        method: 'POST',
        body: {state: previousState}
      }).catch(function () {});
    }
    restoreFocus(state.login.returnFocus);
    state.login.returnFocus = null;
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
    loadCredits(true);
  });
  el('btn-term-clear').addEventListener('click', clearTerminal);
  el('btn-term-copy').addEventListener('click', copyTerminal);
  el('btn-term-bottom').addEventListener('click', function () {
    state.terminal.autoScroll = true;
    hide(el('btn-term-bottom'));
    var box = el('terminal-log');
    box.scrollTop = box.scrollHeight;
  });
  el('terminal-log').addEventListener('scroll', function () {
    var box = el('terminal-log');
    var nearBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 24;
    state.terminal.autoScroll = nearBottom;
    el('btn-term-bottom').hidden = nearBottom;
  });

  el('btn-local').addEventListener('click', openLocal);
  el('btn-local-close').addEventListener('click', closeLocal);
  el('btn-export').addEventListener('click', function () {
    openBackup('export');
  });
  el('btn-import').addEventListener('click', function () {
    openBackup('import');
  });
  el('btn-backup-cancel').addEventListener('click', closeBackup);
  el('btn-backup-ok').addEventListener('click', submitBackup);
  el('backup-overlay').addEventListener('click', function (event) {
    if (event.target === el('backup-overlay') && !state.backup.busy) {
      closeBackup();
    }
  });
  el('backup-password').addEventListener('keydown', function (event) {
    if (event.key === 'Enter') {
      event.preventDefault();
      submitBackup();
    }
  });
  el('backup-path').addEventListener('keydown', function (event) {
    if (event.key === 'Enter') {
      event.preventDefault();
      el('backup-password').focus();
    }
  });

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

  el('btn-login-background').addEventListener('click', function () {
    closeLogin(false, true);
    log('info', '已转到后台等待登录，结果将在终端显示');
  });
  el('btn-login-cancel').addEventListener('click', function () {
    log('info', '已取消添加账号');
    closeLogin(true);
  });

  el('btn-copy').addEventListener('click', function () {
    var login = state.login;
    copyText(login.authUrl, function (ok) {
      if (!login.active) {
        return;
      }
      log(ok ? 'info' : 'error',
        ok ? '登录链接已复制' : '复制失败，请手动选择链接复制');
    });
  });

  el('btn-open').addEventListener('click', function () {
    api('/api/login/open', {
      method: 'POST',
      body: {state: state.login.state}
    }).then(function () {
      log('info', '已在浏览器打开，请完成登录');
    }, function (e) {
      log('error', '打开浏览器失败：' + e.message);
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
    if (!el('backup-overlay').hidden) {
      event.preventDefault();
      if (!state.backup.busy) {
        closeBackup();
      }
      return;
    }
    if (!el('login-overlay').hidden) {
      event.preventDefault();
      closeLogin(true);
    }
  });

  log('info', '面板已就绪');
  loadAccounts();
})();