/* Expense tracker: add/edit sheet + charts. Data comes from json_script blocks. */
var Expenses = (function () {
  function readJson(id) {
    var el = document.getElementById(id);
    if (!el) return null;
    try { return JSON.parse(el.textContent); } catch (e) { return null; }
  }

  var data = readJson('expense-data') || {};
  var quickCategories = readJson('expense-categories-data') || [];
  var manualSubsMeta = readJson('expense-manual-subs-meta') || {};
  var current = null;
  var quickCatTargetId = null;
  var quickCatMode = 'normal';
  var selectMode = false;
  var lastCheckedIndex = -1;
  var _toastTimer = null;
  var _reducedMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  function getCsrfToken() {
    var input = document.querySelector('#expBulkForm input[name="csrfmiddlewaretoken"], #expenseForm input[name="csrfmiddlewaretoken"]');
    return input ? input.value : '';
  }

  function showToast(msg, level) {
    var el = $('expLiveToast');
    var txt = $('expLiveToastText');
    var icon = $('expLiveToastIcon');
    if (!el || !txt) return;
    var isError = level === true || level === 'error';
    var isWarn = level === 'warning';
    txt.textContent = msg;
    if (icon) {
      icon.textContent = isError ? 'error' : (isWarn ? 'warning' : 'check_circle');
      icon.className = 'material-symbols-outlined text-base shrink-0 ' + (isError ? 'text-error' : (isWarn ? 'text-amber-400' : 'text-emerald-400'));
    }
    el.classList.toggle('border-error/40', isError);
    el.classList.toggle('border-amber-500/40', isWarn);
    el.classList.toggle('border-emerald-500/35', !isError && !isWarn);
    el.classList.remove('hidden');
    clearTimeout(_toastTimer);
    _toastTimer = setTimeout(function () {
      el.classList.add('hidden');
    }, isWarn ? 4200 : 3200);
  }

  function $(id) { return document.getElementById(id); }

  function setText(id, text) {
    var el = $(id);
    if (el) el.textContent = text || '';
  }

  function toggle(id, show, display) {
    var el = $(id);
    if (!el) return;
    el.classList.toggle('hidden', !show);
    if (display) el.classList.toggle(display, !!show);
  }

  function syncRemember() {
    var merchant = $('expMerchant').value.trim();
    var category = $('expCategory').value;
    var changed = !current || String(current.category) !== category;
    toggle('expRememberRow', !!(merchant && category && changed), 'flex');
    setText('expRememberName', merchant || 'this merchant');
    var row = $('expRememberRow');
    var hint = row ? row.querySelector('span.block') : null;
    if (hint) {
      hint.textContent = (current && current.is_multi_category_platform)
        ? 'Unchecked updates this order only — future orders keep their default.'
        : 'Future transactions learn from your edit automatically.';
    }
    if (!changed && $('expRemember')) $('expRemember').checked = false;
  }

  function syncManualSubHint() {
    var sel = $('expManualSub');
    var hintEl = $('expManualSubHint');
    var optsEl = $('expSubOptions');
    var learnRow = $('expSubLearnRow');
    var adjustRow = $('expSubAdjustRow');
    var learnCb = $('expLearnSubKw');
    var adjustCb = $('expAdjustSubPlaceholder');
    var subBox = $('expSubBox');
    var isCredit = !!($('expDirCredit') && $('expDirCredit').checked);
    if (subBox) subBox.classList.toggle('hidden', isCredit);
    if (!sel || isCredit) return;

    var subId = sel.value;
    var meta = subId ? manualSubsMeta[String(subId)] : null;
    if (!meta) {
      if (hintEl) { hintEl.textContent = ''; hintEl.classList.add('hidden'); }
      if (optsEl) { optsEl.classList.add('hidden'); optsEl.classList.remove('flex'); }
      if (learnCb) learnCb.checked = false;
      return;
    }

    // Auto-fill category when left uncategorised
    var catSel = $('expCategory');
    if (catSel && !catSel.value && meta.category_id) {
      catSel.value = meta.category_id;
      syncRemember();
    }

    var amtNum = parseFloat(($('expAmount') && $('expAmount').value || '0').replace(/,/g, '')) || 0;
    var planNum = parseFloat(meta.amount) || 0;
    var paidNum = parseFloat(meta.paid_total) || 0;
    var remNum = parseFloat(meta.remaining) || 0;
    var isOnlineEdit = !!(current && current.source_code && current.source_code !== 'MANUAL');
    var isNewLink = !current || String(current.manual_subscription || '') !== String(subId);

    var msg = '';
    if (isOnlineEdit && meta.has_manual_placeholder) {
      if (amtNum >= planNum) {
        msg = 'Manual ₹' + Math.round(planNum).toLocaleString('en-IN') + ' cash entry exists this month — saving will replace it (zero double-counting).';
      } else if (amtNum > 0) {
        var nextBal = Math.max(0, planNum - amtNum);
        msg = 'Manual cash entry exists — saving will adjust its cash balance to ₹' + Math.round(nextBal).toLocaleString('en-IN') + '.';
      }
    } else if (amtNum > 0 && amtNum < (remNum > 0 ? remNum : planNum)) {
      var target = remNum > 0 ? remNum : planNum;
      var leftAfter = Math.max(0, target - amtNum);
      msg = 'Tracked as partial payment toward ' + meta.name + ' (₹' + Math.round(leftAfter).toLocaleString('en-IN') + ' remaining after save).';
    } else if (paidNum > 0 && remNum > 0) {
      msg = '₹' + Math.round(paidNum).toLocaleString('en-IN') + ' paid of ₹' + Math.round(planNum).toLocaleString('en-IN') + ' · ₹' + Math.round(remNum).toLocaleString('en-IN') + ' remaining.';
    } else {
      msg = meta.name + ' · ₹' + Math.round(planNum).toLocaleString('en-IN') + '/mo.';
    }

    if (hintEl) {
      hintEl.textContent = msg;
      hintEl.classList.toggle('hidden', !msg);
    }
    if (optsEl) {
      var showOpts = isOnlineEdit;
      optsEl.classList.toggle('hidden', !showOpts);
      optsEl.classList.toggle('flex', showOpts);
      if (learnRow) learnRow.classList.toggle('hidden', !isOnlineEdit);
      if (adjustRow) adjustRow.classList.toggle('hidden', !(isOnlineEdit && meta.has_manual_placeholder));
      if (learnCb && isNewLink && isOnlineEdit) learnCb.checked = true;
      if (adjustCb) adjustCb.checked = true;
    }
  }

  function onManualSubChange() {
    var sel = $('expManualSub');
    var subId = sel ? sel.value : '';
    var meta = subId ? manualSubsMeta[String(subId)] : null;
    var catSel = $('expCategory');
    if (catSel && meta && meta.category_id) {
      catSel.value = meta.category_id;
      syncRemember();
    }
    syncManualSubHint();
  }

  function safeExpenseUrl(url, fallback) {
    return (typeof url === 'string' && /^\/expenses\/\d+\/(?:[a-z-]+\/)+$/.test(url)) ? url : fallback;
  }

  function getCashParkMeta(expId) {
    var safeId = parseInt(expId, 10);
    var row = (!isNaN(safeId) && safeId > 0)
      ? document.querySelector('.exp-ledger-row[data-exp-id="' + safeId + '"]')
      : null;
    var ds = row ? row.dataset : null;
    return {
      isCashPark: ds ? ds.isCashPark === '1' : !!(current && current.is_cash_park),
      allocated: parseFloat((ds && ds.cpAllocated) || (current && current.cp_allocated) || 0) || 0,
      remaining: parseFloat((ds && ds.cpRemaining) || (current && current.cp_remaining) || 0) || 0,
      closed: parseFloat((ds && ds.cpClosed) || (current && current.cp_closed) || 0) || 0,
      funded: parseFloat((ds && ds.cpFunded) || (current && current.cp_funded_amount) || 0) || 0,
    };
  }

  function syncCashParkModalUI() {
    var isCredit = !!($('expDirCredit') && $('expDirCredit').checked);
    var toggleForm = $('expCashParkToggleForm');
    var toggleAction = $('expCashParkToggleAction');
    var deductCb = $('expDeductCashPark');

    if (current) {
      var expId = parseInt(current.id, 10);
      var cp = getCashParkMeta(expId);
      toggle('expDeductCashParkRow', false, 'flex');
      if (deductCb) deductCb.checked = false;

      if (toggleForm && !isNaN(expId) && expId > 0) {
        var tmpl = toggleForm.dataset.toggleUrlTemplate || '/expenses/0/cash-park/toggle/';
        var targetUrl = tmpl.replace('/0/', '/' + expId + '/');
        toggleForm.action = safeExpenseUrl(targetUrl, '/expenses/' + expId + '/cash-park/toggle/');
      }

      if (cp.isCashPark) {
        var statusParts = [inr(cp.allocated) + ' allocated'];
        statusParts.push(cp.remaining > 0 ? (inr(cp.remaining) + ' left') : 'Settled');
        if (cp.closed > 0) statusParts.push(inr(cp.closed) + ' closed');
        setText('expCashParkStatusText', statusParts.join(' · '));
        toggle('expCashParkBox', true, 'flex');

        var allocBtn = $('expCpAllocateBtn');
        if (allocBtn) {
          allocBtn.dataset.cpLotId = String(expId);
          allocBtn.dataset.cpLotRemaining = String(cp.remaining);
          allocBtn.classList.toggle('hidden', cp.remaining <= 0);
        }
        var unparkBtn = $('expCpUnparkBtn');
        var unparkHint = $('expCpUnparkHint');
        if (toggleAction) toggleAction.value = 'unpark';
        if (unparkBtn) {
          unparkBtn.classList.toggle('hidden', cp.allocated > 0);
          unparkBtn.disabled = cp.allocated > 0;
        }
        if (unparkHint) unparkHint.classList.toggle('hidden', cp.allocated <= 0);

        toggle('expCashParkFundedBox', false, 'flex');
        toggle('expMoveToCashParkRow', false, 'flex');
      } else {
        toggle('expCashParkBox', false, 'flex');
        if (cp.funded > 0) {
          setText('expCashParkFundedText', 'Funded from Cash Park (' + inr(cp.funded) + ')');
          toggle('expCashParkFundedBox', true, 'flex');
        } else {
          toggle('expCashParkFundedBox', false, 'flex');
        }
        var canPark = !isCredit && cp.funded <= 0;
        if (toggleAction) toggleAction.value = 'park';
        toggle('expMoveToCashParkRow', canPark, 'flex');
      }
    } else {
      toggle('expCashParkBox', false, 'flex');
      toggle('expCashParkFundedBox', false, 'flex');
      toggle('expMoveToCashParkRow', false, 'flex');
      var showDeduct = !isCredit;
      toggle('expDeductCashParkRow', showDeduct, 'flex');
      if (!showDeduct && deductCb) deductCb.checked = false;
    }
  }

  function open(id) {
    var form = $('expenseForm');
    if (!form) return;
    current = id ? data[String(id)] : null;
    form.reset();
    if ($('expRemember')) $('expRemember').checked = false;

    if (current) {
      var expId = parseInt(current.id, 10);
      if (!isNaN(expId) && expId > 0) {
        form.action = safeExpenseUrl(current.edit_url, '/expenses/' + expId + '/edit/');
        if ($('expReviewForm')) $('expReviewForm').action = safeExpenseUrl(current.review_url, '/expenses/' + expId + '/review/');
        if ($('expDeleteForm')) $('expDeleteForm').action = safeExpenseUrl(current.delete_url, '/expenses/' + expId + '/delete/');
      }
      setText('expModalTitle', 'Edit expense');
      $('expAmount').value = String(current.amount).replace(/\.00$/, '');
      $('expMerchant').value = current.merchant;
      $('expDate').value = current.txn_date;
      $('expCategory').value = current.category;
      if ($('expManualSub')) $('expManualSub').value = current.manual_subscription || '';
      $('expSource').value = current.payment_source;
      $('expMember').value = current.member;
      $('expNotes').value = current.notes || '';
      (current.direction === 'CREDIT' ? $('expDirCredit') : $('expDirDebit')).checked = true;
      syncManualSubHint();

      var reasons = $('expFlagReasons');
      reasons.replaceChildren();
      (current.flag_reasons || []).forEach(function (r) {
        var li = document.createElement('li');
        li.textContent = r;
        reasons.appendChild(li);
      });
      toggle('expFlagBox', current.flagged, 'flex');
      toggle('expTriageBox', !!current.is_upi_ambiguous, 'flex');

      if (current.is_refunded || current.is_credit_refund) {
        if (current.is_refunded) {
          setText('expRefundDetail', 'Refunded on ' + (current.refund_date || 'card') + ' · ₹' + current.refunded_amount + ' refunded (Net: ₹' + current.net_amount + ')');
        } else {
          setText('expRefundDetail', 'Refund / reversal received on ' + (current.txn_date || 'card') + ' · ₹' + current.amount + ' credited back to your account');
        }
        toggle('expRefundBox', true, 'flex');
      } else {
        toggle('expRefundBox', false);
      }

      if (current.is_emi) {
        var emiTxt = 'Active EMI transaction';
        if (current.emi_installment_num && current.emi_total_installments) {
          var pending = Math.max(0, current.emi_total_installments - current.emi_installment_num);
          emiTxt = 'Installment #' + current.emi_installment_num + ' of ' + current.emi_total_installments + ' · ' + (pending === 0 ? 'Final installment' : (pending + ' pending'));
        } else if (current.emi_installment_num) {
          emiTxt = 'Installment #' + current.emi_installment_num + ' · Tenure unknown';
        }
        if (current.emi_reference) emiTxt += ' (Loan ••' + current.emi_reference + ')';
        setText('expEmiDetail', emiTxt);
        toggle('expEmiBox', true, 'flex');
      } else {
        toggle('expEmiBox', false);
      }
      if ($('expIsEmi')) $('expIsEmi').checked = !!current.is_emi;
      if ($('expEmiInstallmentNum')) $('expEmiInstallmentNum').value = current.emi_installment_num || '';
      if ($('expEmiTotalInstallments')) $('expEmiTotalInstallments').value = current.emi_total_installments || '';
      toggle('expEmiFields', !!current.is_emi, 'flex');
      syncEmiPending();

      setText('expMetaSource', current.source);
      setText('expMetaCat', current.category_source);
      setText('expMetaRaw', current.raw);
      setText('expMetaSubject', current.subject);
      toggle('expMetaRawLbl', !!current.raw);
      toggle('expMetaRaw', !!current.raw);
      toggle('expMetaSubjLbl', !!current.subject);
      toggle('expMetaSubject', !!current.subject);
      toggle('expMeta', true);
      toggle('expDeleteBtn', true, 'inline-flex');
    } else {
      form.action = '/expenses/add/';
      setText('expModalTitle', 'Add expense');
      $('expDate').value = new Date().toLocaleDateString('en-CA');
      var self = document.querySelector('#expMember option[data-self]');
      if (self) $('expMember').value = self.value;
      if ($('expManualSub')) $('expManualSub').value = '';
      syncManualSubHint();
      if ($('expIsEmi')) $('expIsEmi').checked = false;
      if ($('expEmiInstallmentNum')) $('expEmiInstallmentNum').value = '';
      if ($('expEmiTotalInstallments')) $('expEmiTotalInstallments').value = '';
      toggle('expEmiFields', false);
      setText('expEmiPendingNote', '');
      toggle('expFlagBox', false, 'flex');
      toggle('expTriageBox', false, 'flex');
      toggle('expRefundBox', false);
      toggle('expEmiBox', false);
      toggle('expMeta', false);
      toggle('expDeleteBtn', false, 'inline-flex');
    }
    syncRemember();
    syncCashParkModalUI();
    openModal('expenseModal');
    if (!current) setTimeout(function () { $('expAmount').focus(); }, 60);
  }

  function remove() {
    if (!current) return;
    var cp = getCashParkMeta(current.id);
    var msg;
    if (cp.isCashPark) {
      msg = 'Remove this Cash Park withdrawal? Any logged cash expenses linked to it will stay in your ledger.';
    } else if (current.source === 'Manual') {
      msg = 'Delete this expense? This cannot be undone.';
    } else {
      msg = 'Remove this ' + current.source.toLowerCase() + ' transaction? It will not be re-imported on the next sync.';
    }
    confirmDelete('expDeleteForm', msg);
  }

  /* ── Charts ─────────────────────────────────────────────────────── */

  var ORANGE = '#fb923c';
  var _paceChartInstance = null;
  var _trendChartInstance = null;
  var _trendChartArgs = null;

  function palette() {
    var dark = document.documentElement.getAttribute('data-theme') !== 'winter';
    return {
      dark: dark,
      grid: dark ? 'rgba(226, 232, 240, 0.06)' : 'rgba(15, 23, 42, 0.07)',
      tick: dark ? '#94a3b8' : '#475569',
      muted: dark ? 'rgba(226, 232, 240, 0.30)' : 'rgba(15, 23, 42, 0.30)',
      soft: dark ? 'rgba(148, 163, 184, 0.24)' : 'rgba(100, 116, 139, 0.24)',
      label: dark ? '#cbd5e1' : '#334155',
      pointBorder: dark ? '#0b0f17' : '#ffffff',
    };
  }

  // Draws a short ₹ value above each bar of the first dataset (readable on phones without tapping).
  var barValues = {
    id: 'expBarValues',
    afterDatasetsDraw: function (chart) {
      var meta = chart.getDatasetMeta(0);
      var ctx = chart.ctx;
      ctx.save();
      ctx.font = '600 10px Inter, ui-sans-serif, system-ui, sans-serif';
      ctx.textAlign = 'center';
      ctx.fillStyle = palette().label;
      meta.data.forEach(function (bar, i) {
        var v = chart.data.datasets[0].data[i];
        if (v) ctx.fillText(inrShort(v), bar.x, Math.max(12, bar.y - 5));
      });
      ctx.restore();
    },
  };

  function inr(v) {
    return '₹' + Math.round(v).toLocaleString('en-IN');
  }

  function inrShort(v) {
    if (v >= 1e7) return '₹' + (v / 1e7).toFixed(1) + 'Cr';
    if (v >= 1e5) return '₹' + (v / 1e5).toFixed(1) + 'L';
    if (v >= 1e3) return '₹' + Math.round(v / 1e3) + 'K';
    return '₹' + Math.round(v);
  }

  var tooltip = {
    backgroundColor: 'rgba(17, 23, 34, 0.95)',
    borderColor: 'rgba(226, 232, 240, 0.16)',
    borderWidth: 1,
    titleColor: '#f8fafc',
    bodyColor: '#cbd5e1',
    padding: 10,
    cornerRadius: 8,
    displayColors: false,
    titleFont: { family: "'Inter', system-ui, sans-serif", size: 12, weight: '600' },
    bodyFont: { family: "'Inter', system-ui, sans-serif", size: 12 },
  };

  function cumulative(values, upto) {
    var out = [], run = 0;
    for (var i = 0; i < values.length; i++) {
      run += values[i];
      out.push(upto != null && i >= upto ? null : run);
    }
    return out;
  }

  // This month's running total against last month's, so a big day-1 rent payment doesn't hide the rest.
  function paceChart(canvas, d) {
    if (_paceChartInstance) _paceChartInstance.destroy();
    var c = palette();
    var days = Math.max(d.daily.length, d.prev_daily.length);
    var labels = [];
    for (var i = 1; i <= days; i++) labels.push(i);
    var current = cumulative(d.daily, d.upto);
    var previous = cumulative(d.prev_daily);
    var last = d.upto - 1;
    _paceChartInstance = new Chart(canvas, {
      type: 'line',
      data: {
        labels: labels,
        datasets: [
          {
            label: d.label, data: current, borderColor: ORANGE, borderWidth: 2.5, tension: 0.25,
            backgroundColor: function (ctx) {
              var area = ctx.chart.chartArea;
              if (!area) return 'transparent';
              var g = ctx.chart.ctx.createLinearGradient(0, area.top, 0, area.bottom);
              g.addColorStop(0, 'rgba(251,146,60,0.26)');
              g.addColorStop(1, 'rgba(251,146,60,0)');
              return g;
            },
            fill: true,
            pointRadius: function (ctx) { return ctx.dataIndex === last ? 4 : 0; },
            pointBackgroundColor: ORANGE, pointBorderColor: c.pointBorder, pointBorderWidth: 2, pointHoverRadius: 5,
          },
          {
            label: d.prev_label, data: previous, borderColor: c.muted, borderWidth: 1.5, borderDash: [4, 4],
            tension: 0.25, pointRadius: 0, pointHoverRadius: 3, fill: false,
          },
        ],
      },
      options: {
        responsive: true, maintainAspectRatio: false,
        animation: _reducedMotion ? false : { duration: 600 },
        interaction: { mode: 'index', intersect: false },
        layout: { padding: { top: 8, right: 6, left: 4, bottom: 2 } },
        plugins: {
          legend: { display: false },
          tooltip: Object.assign({}, tooltip, {
            displayColors: true, usePointStyle: true,
            callbacks: {
              title: function (items) { return 'By day ' + items[0].label; },
              label: function (item) { return item.raw == null ? null : ' ' + item.dataset.label + '  ' + inr(item.raw); },
            },
          }),
        },
        scales: {
          x: {
            grid: { display: false }, border: { display: false },
            ticks: { color: c.tick, font: { family: "'Inter', system-ui, sans-serif", size: 9.5 }, maxRotation: 0, autoSkip: false,
                     callback: function (v, i) { var n = i + 1; return n === 1 || n % 7 === 0 || n === days ? n : ''; } },
          },
          y: { display: false, beginAtZero: true },
        },
      },
    });
  }

  function trendChart(canvas, d) {
    _trendChartArgs = [canvas, d];
    if (_trendChartInstance) _trendChartInstance.destroy();
    var c = palette();
    var datasets = [{
      type: 'bar', data: d.values, borderRadius: 6, borderSkipped: false, maxBarThickness: 34,
      backgroundColor: d.values.map(function (_, i) { return i === d.selected ? ORANGE : c.soft; }),
    }];
    if (d.avg) {
      datasets.push({
        type: 'line', data: d.values.map(function () { return d.avg; }), borderColor: c.muted,
        borderWidth: 1.5, borderDash: [4, 4], pointRadius: 0, pointHoverRadius: 0,
      });
    }
    _trendChartInstance = new Chart(canvas, {
      data: { labels: d.labels, datasets: datasets },
      plugins: [barValues],
      options: {
        responsive: true, maintainAspectRatio: false,
        animation: _reducedMotion ? false : { duration: 550 },
        layout: { padding: { top: 20, right: 6, left: 6, bottom: 2 } },
        onClick: function (_, els) {
          if (els.length) window.location.search = '?m=' + d.params[els[0].index];
        },
        onHover: function (evt, els) {
          if (evt && evt.native && evt.native.target) {
            evt.native.target.style.cursor = els.length ? 'pointer' : 'default';
          }
        },
        plugins: {
          legend: { display: false },
          tooltip: Object.assign({}, tooltip, {
            filter: function (item) { return item.datasetIndex === 0; },
            callbacks: {
              label: function (item) { return inr(item.raw) + (d.partial[item.dataIndex] ? ' so far' : ''); },
              afterLabel: function () { return d.avg ? 'Average ' + inr(d.avg) : ''; },
            },
          }),
        },
        scales: {
          x: { grid: { display: false }, border: { display: false }, ticks: { color: c.tick, font: { family: "'Inter', system-ui, sans-serif", size: 10 }, maxRotation: 0 } },
          y: { display: false, beginAtZero: true },
        },
      },
    });
  }

  // Vault's chart palette: distinct hues when stacked.
  var STACK_COLORS = ['#6366f1', '#8b5cf6', '#10b981', '#eab308', '#f43f5e'];
  var _yearChartInstance = null;
  var _yearChartData = null;
  var _yearChartCanvas = null;
  var _yearChartMode = 'stacked';

  var yearTopValues = {
    id: 'expYearTopValues',
    afterDatasetsDraw: function (chart) {
      var d = _yearChartData;
      if (!d || !d.totals) return;
      var ctx = chart.ctx;
      var barDatasetIndices = [];
      chart.data.datasets.forEach(function (ds, idx) {
        if (ds.type === 'bar' && chart.isDatasetVisible(idx)) barDatasetIndices.push(idx);
      });
      if (!barDatasetIndices.length) return;
      ctx.save();
      ctx.font = '600 9.5px Inter, ui-sans-serif, system-ui, sans-serif';
      ctx.textAlign = 'center';
      ctx.fillStyle = palette().label;
      d.labels.forEach(function (_, i) {
        var topY = Infinity;
        var barX = null;
        var sum = 0;
        barDatasetIndices.forEach(function (dsIdx) {
          var val = chart.data.datasets[dsIdx].data[i] || 0;
          if (val > 0) {
            sum += val;
            var meta = chart.getDatasetMeta(dsIdx);
            var el = meta && meta.data && meta.data[i];
            if (el) {
              barX = el.x;
              if (el.y < topY) topY = el.y;
            }
          }
        });
        if (sum > 0 && barX != null && topY < Infinity) {
          ctx.fillText(inrShort(sum), barX, Math.max(12, topY - 5));
        }
      });
      ctx.restore();
    },
  };

  function buildYearDatasets(d, mode, c) {
    var datasets = [];
    if (mode === 'total' && d.totals) {
      var peak = Math.max.apply(null, d.totals);
      datasets.push({
        type: 'bar',
        label: 'Monthly spend',
        data: d.totals,
        stack: 'spend',
        backgroundColor: d.totals.map(function (v, i) {
          if (d.partial && d.partial[i]) return 'rgba(251, 146, 60, 0.65)';
          if (peak > 0 && v === peak) return '#f43f5e';
          return ORANGE;
        }),
        hoverBackgroundColor: ORANGE,
        borderRadius: { topLeft: 6, topRight: 6 },
        borderSkipped: false,
        maxBarThickness: 32,
      });
    } else {
      datasets = d.stack.map(function (s, i) {
        var color = s.hue == null ? 'rgba(148,163,184,0.55)' : STACK_COLORS[i % STACK_COLORS.length];
        return {
          type: 'bar', label: s.label, data: s.values, stack: 'spend',
          backgroundColor: color, hoverBackgroundColor: color,
          borderRadius: i === d.stack.length - 1 ? { topLeft: 5, topRight: 5 } : 0, borderSkipped: false,
          maxBarThickness: 30,
        };
      });
    }
    if (d.avg) {
      datasets.push({
        type: 'line', label: 'Monthly average', data: d.labels.map(function () { return d.avg; }),
        borderColor: c.muted, borderWidth: 1.5, borderDash: [4, 4], pointRadius: 0, pointHoverRadius: 0, stack: 'avg',
      });
    }
    return datasets;
  }

  function yearChart(canvas, d) {
    _yearChartCanvas = canvas;
    _yearChartData = d;
    var c = palette();
    if (_yearChartInstance) {
      _yearChartInstance.destroy();
    }
    var isNarrow = window.innerWidth < 640;
    var datasets = buildYearDatasets(d, _yearChartMode, c);
    _yearChartInstance = new Chart(canvas, {
      data: { labels: d.labels, datasets: datasets },
      plugins: [yearTopValues],
      options: {
        responsive: true, maintainAspectRatio: false,
        animation: _reducedMotion ? false : { duration: 550 },
        layout: { padding: { top: 24, left: 6, right: 6, bottom: 6 } },
        interaction: { mode: 'index', intersect: false },
        onClick: function (_, els) {
          if (els.length && d && d.params) {
            var rawParam = d.params[els[0].index];
            if (rawParam && /^\d{4}-\d{2}$/.test(String(rawParam))) {
              window.location.href = '/expenses/?m=' + encodeURIComponent(rawParam);
            }
          }
        },
        onHover: function (evt, els) {
          if (evt && evt.native && evt.native.target) {
            evt.native.target.style.cursor = els.length ? 'pointer' : 'default';
          }
        },
        plugins: {
          legend: {
            display: _yearChartMode === 'stacked',
            position: 'bottom',
            labels: { color: c.label, usePointStyle: true, pointStyle: 'circle', boxWidth: 7, boxHeight: 7, padding: 12, font: { family: "'Inter', system-ui, sans-serif", size: 11 },
                      filter: function (item) { return item.text !== 'Monthly average'; } },
          },
          tooltip: Object.assign({}, tooltip, {
            displayColors: true, usePointStyle: true, itemSort: function (a, b) { return b.raw - a.raw; },
            filter: function (item) { return item.raw > 0 && item.dataset.type === 'bar'; },
            callbacks: {
              label: function (item) {
                var suffix = (_yearChartMode === 'total' && d.partial && d.partial[item.dataIndex]) ? ' (in progress)' : '';
                return ' ' + item.dataset.label + '  ' + inr(item.raw) + suffix;
              },
              footer: function (items) {
                if (_yearChartMode === 'total') {
                  return d.avg ? 'Monthly avg  ' + inr(d.avg) : '';
                }
                var t = items.reduce(function (s, i) { return s + (i.dataset.type === 'bar' ? i.raw : 0); }, 0);
                return 'Total  ' + inr(t);
              },
            },
          }),
        },
        scales: {
          x: { stacked: true, grid: { display: false }, border: { display: false },
               ticks: { color: c.tick, font: { family: "'Inter', system-ui, sans-serif", size: isNarrow ? 9.5 : 10, weight: '600' }, maxRotation: isNarrow ? 35 : 0, autoSkip: false } },
          y: {
            stacked: true, beginAtZero: true, grid: { color: c.grid }, border: { display: false },
            ticks: { color: c.tick, font: { family: "'Inter', system-ui, sans-serif", size: 10 }, maxTicksLimit: 5, callback: inrShort },
          },
        },
      },
    });
  }

  function setYearChartMode(mode) {
    if (!_yearChartCanvas || !_yearChartData) return;
    _yearChartMode = mode === 'total' ? 'total' : 'stacked';
    yearChart(_yearChartCanvas, _yearChartData);
    var btnStacked = $('yearChartBtnStacked');
    var btnTotal = $('yearChartBtnTotal');
    if (btnStacked && btnTotal) {
      var isStacked = _yearChartMode === 'stacked';
      btnStacked.classList.toggle('bg-primary', isStacked);
      btnStacked.classList.toggle('text-primary-content', isStacked);
      btnStacked.classList.toggle('is-active', isStacked);
      btnStacked.classList.toggle('opacity-60', !isStacked);
      btnTotal.classList.toggle('bg-primary', !isStacked);
      btnTotal.classList.toggle('text-primary-content', !isStacked);
      btnTotal.classList.toggle('is-active', !isStacked);
      btnTotal.classList.toggle('opacity-60', isStacked);
    }
  }

  function toggleEmi(enable) {
    var cb = $('expIsEmi');
    if (cb) cb.checked = !!enable;
    toggle('expEmiBox', !!enable, 'flex');
    toggle('expEmiFields', !!enable, 'flex');
    if (enable) {
      syncEmiPending();
    } else {
      var cat = $('expCategory');
      if (cat && cat.selectedOptions && cat.selectedOptions[0] && cat.selectedOptions[0].text.indexOf('EMI') !== -1) {
        cat.value = '';
      }
    }
  }

  function syncEmiPending() {
    var numEl = $('expEmiInstallmentNum');
    var totEl = $('expEmiTotalInstallments');
    var noteEl = $('expEmiPendingNote');
    if (!numEl || !totEl || !noteEl) return;
    var num = parseInt(numEl.value, 10);
    var tot = parseInt(totEl.value, 10);
    if (!isNaN(tot) && tot > 0) {
      if (!isNaN(num) && num > 0) {
        var pending = Math.max(0, tot - num);
        noteEl.textContent = pending === 0 ? '✓ Final installment' : (pending + ' installment' + (pending === 1 ? '' : 's') + ' pending');
        noteEl.className = 'text-xs font-semibold tabular-nums ' + (pending === 0 ? 'text-emerald-400' : 'text-indigo-300');
      } else {
        noteEl.textContent = tot + ' total installments';
        noteEl.className = 'text-xs font-semibold tabular-nums text-indigo-300';
      }
    } else {
      noteEl.textContent = '';
    }
  }

  /* ── Inline Quick Category Picker & UPI Triage ────────────────── */

  function buildQuickCatBtn(cat, activeCatId) {
    var isActive = String(cat.id) === activeCatId;
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'flex items-center gap-2.5 px-2.5 py-2 min-h-11 lg:min-h-9 rounded-xl border text-left transition-colors cursor-pointer ' +
      (isActive
        ? 'bg-primary/15 border-primary/40 text-base-content font-bold'
        : 'bg-base-200/50 border-[var(--v-hairline)] text-base-content/90 hover:bg-[var(--v-hover)] hover:border-primary/30');
    btn.addEventListener('click', function () { applyQuickCat(cat.id); });

    var avatar = document.createElement('span');
    avatar.className = 'jw-type-avatar shrink-0';
    avatar.style.setProperty('--h', String(cat.hue || 230));
    avatar.style.width = '1.85rem';
    avatar.style.height = '1.85rem';
    avatar.style.borderRadius = '0.5rem';
    var iconSpan = document.createElement('span');
    iconSpan.className = 'icon-filled material-symbols-outlined text-sm';
    iconSpan.textContent = cat.icon || 'category';
    avatar.appendChild(iconSpan);

    var label = document.createElement('span');
    label.className = 'text-xs truncate flex-1';
    label.textContent = cat.name;

    btn.appendChild(avatar);
    btn.appendChild(label);

    if (isActive) {
      var check = document.createElement('span');
      check.className = 'material-symbols-outlined text-base text-primary shrink-0';
      check.textContent = 'check';
      btn.appendChild(check);
    }
    return btn;
  }

  function renderQuickCatList(filterText) {
    var container = $('quickCatList');
    if (!container) return;
    var q = (filterText || '').trim().toLowerCase();
    var item = quickCatTargetId ? data[String(quickCatTargetId)] : null;
    var activeCatId = item ? String(item.category || '') : '';
    var isTriageExpense = quickCatMode === 'triage_expense';
    container.replaceChildren();

    var coreCats = [];
    var systemCats = [];
    quickCategories.forEach(function (cat) {
      if (isTriageExpense && cat.kind !== 'SPEND') return;
      if (q && cat.name.toLowerCase().indexOf(q) === -1) return;
      if (cat.is_system || cat.kind === 'TRANSFER') {
        systemCats.push(cat);
      } else {
        coreCats.push(cat);
      }
    });

    coreCats.forEach(function (cat) {
      container.appendChild(buildQuickCatBtn(cat, activeCatId));
    });

    if (systemCats.length && !isTriageExpense) {
      if (coreCats.length) {
        var divider = document.createElement('div');
        divider.className = 'col-span-full border-t border-[var(--v-hairline)] pt-2 mt-1 text-xs font-medium text-base-content/55 px-1';
        divider.textContent = 'Transfers & Non-spend';
        container.appendChild(divider);
      }
      systemCats.forEach(function (cat) {
        container.appendChild(buildQuickCatBtn(cat, activeCatId));
      });
    }

    if (!coreCats.length && !(systemCats.length && !isTriageExpense)) {
      var empty = document.createElement('p');
      empty.className = 'col-span-full text-xs text-base-content/55 text-center py-6';
      empty.textContent = 'No matching categories';
      container.appendChild(empty);
    }
  }

  function openQuickCat(id, evt, opts) {
    if (evt) evt.stopPropagation();
    var item = data[String(id)];
    if (!item) {
      open(id);
      return;
    }
    opts = opts || {};
    quickCatMode = opts.triageMode ? 'triage_expense' : 'normal';
    quickCatTargetId = parseInt(id, 10);
    setText('quickCatTitle', item.merchant || 'Categorise expense');
    setText(
      'quickCatSub',
      opts.triageMode
        ? ('Pick expense category · ₹' + String(item.amount).replace(/\.00$/, ''))
        : ('₹' + String(item.amount).replace(/\.00$/, '') + ' · ' + (item.txn_date || ''))
    );
    setText(
      'quickCatRememberPrefix',
      opts.triageMode
        ? 'Remember this choice for'
        : (item.is_multi_category_platform
          ? 'Set as default for future & past orders at'
          : 'Also re-file past transactions for')
    );
    setText('quickCatMerchantLbl', item.merchant || 'this merchant');
    var rem = $('quickCatRemember');
    if (rem) rem.checked = !!opts.remember;
    var search = $('quickCatSearch');
    if (search) search.value = '';
    var clearBtn = $('quickCatClearBtn');
    if (clearBtn) clearBtn.classList.toggle('hidden', opts.triageMode || !item.category);
    renderQuickCatList('');
    openModal('quickCatModal');
    if (search && window.innerWidth >= 1024) {
      setTimeout(function () { search.focus(); }, 60);
    }
  }

  function openFullFromQuickCat() {
    var id = quickCatTargetId;
    closeModal('quickCatModal');
    if (id) open(id);
  }

  function updateRowCategoryUI(expId, cat, catSource, opts) {
    var safeId = parseInt(expId, 10);
    if (isNaN(safeId) || safeId <= 0) return;
    var row = document.querySelector('.exp-ledger-row[data-exp-id="' + safeId + '"]');
    if (!row) return;
    opts = opts || {};
    var item = data[String(safeId)];
    var strip = row.querySelector('[data-exp-triage-strip]');
    var wasTriage = !!(item && item.needs_triage) || !!strip;
    var wasUpiAmbiguous = !!(item && item.is_upi_ambiguous) || !!strip;
    if (item) {
      item.category = cat ? String(cat.id) : '';
      item.category_source = catSource || 'Manual';
      if (opts.clearTriage) {
        item.review_reason = '';
        item.is_upi_ambiguous = false;
        item.needs_triage = false;
      }
    }
    var btn = row.querySelector('.exp-quick-cat-btn');
    var nameEl = row.querySelector('[data-exp-cat-name]');
    var aiEl = row.querySelector('[data-exp-cat-ai]');
    if (aiEl) aiEl.remove();

    if (nameEl) {
      nameEl.textContent = cat ? cat.name : 'Categorise';
    }
    if (btn) {
      if (cat) {
        btn.className = 'exp-quick-cat-btn inline-flex items-center gap-1 px-2 py-0.5 !min-h-11 lg:!min-h-6 rounded-lg text-xs font-medium transition-colors cursor-pointer bg-base-200/80 border border-[var(--v-hairline-strong)] text-base-content/85 hover:border-primary/40 hover:text-base-content';
      } else {
        btn.className = 'exp-quick-cat-btn inline-flex items-center gap-1 px-2 py-0.5 !min-h-11 lg:!min-h-6 rounded-lg text-xs font-semibold transition-colors cursor-pointer bg-amber-500/10 border border-amber-500/30 text-amber-300 hover:bg-amber-500/20';
      }
    }

    var avatar = row.querySelector('[data-exp-avatar]');
    var iconEl = row.querySelector('[data-exp-avatar-icon]');
    if (avatar && iconEl && item) {
      var isCcPay = cat && cat.name === 'Credit Card Payment';
      var isTransfer = cat && cat.kind === 'TRANSFER';
      var isCredit = item.direction === 'CREDIT';
      var hue = cat ? cat.hue : (isCredit ? 160 : 40);
      var icon = isCcPay
        ? 'credit_score'
        : (isTransfer ? (cat.icon || 'swap_horiz') : (isCredit ? 'replay' : (cat ? (cat.icon || 'category') : 'receipt_long')));
      avatar.style.setProperty('--h', String(hue));
      iconEl.textContent = icon;
    }

    if (opts.clearTriage) {
      if (strip) strip.remove();
      if (!opts.stillNeedsReview) {
        var badge = row.querySelector('[data-exp-review-badge]');
        if (badge) badge.remove();
        row.classList.remove('bg-amber-500/5');
      }
      if (wasTriage) {
        var pillCnt = $('expTriagePillCount');
        if (pillCnt) {
          var nextPill = Math.max(0, (parseInt(pillCnt.textContent, 10) || 0) - 1);
          if (nextPill > 0) {
            pillCnt.textContent = String(nextPill);
          } else {
            var pillLink = pillCnt.closest('a');
            if (pillLink && !pillLink.classList.contains('is-active')) {
              pillLink.remove();
            } else {
              pillCnt.textContent = '0';
            }
          }
        }
      }
      if (wasUpiAmbiguous) {
        var bannerCnt = $('expUpiTriageBannerCount');
        var banner = $('expUpiTriageBanner');
        if (bannerCnt) {
          var nextBanner = Math.max(0, (parseInt(bannerCnt.textContent, 10) || 0) - 1);
          if (nextBanner > 0) {
            bannerCnt.textContent = String(nextBanner);
          } else if (banner) {
            banner.remove();
          }
        }
      }
    }
  }

  function formatRuleFeedback(baseMsg, res) {
    if (res.rule_status === 'conflicted') {
      var cats = (res.conflict_categories && res.conflict_categories.length)
        ? (' (' + res.conflict_categories.slice(0, 3).join(' / ') + ')')
        : '';
      return {
        msg: 'Mixed categories for ' + (res.merchant || 'merchant') + cats + ' — future txns will ask you',
        level: 'warning',
      };
    }
    if (res.rule_status === 'txn_only') {
      return {
        msg: baseMsg + ' (this order only — future orders keep default)',
        level: false,
      };
    }
    var msg = baseMsg;
    if (res.learned_count > 0) {
      msg += ' (+' + res.learned_count + ' similar updated)';
    } else if (res.rule_status === 'learned') {
      msg += ' (remembered)';
    }
    return { msg: msg, level: false };
  }

  function applyQuickCat(catId) {
    var expId = parseInt(quickCatTargetId, 10);
    if (isNaN(expId) || expId <= 0) return;
    var rem = $('quickCatRemember');
    var remember = !!(rem && rem.checked && catId);

    if (quickCatMode === 'triage_expense') {
      closeModal('quickCatModal');
      submitTriage(expId, 'expense', catId, null, remember);
      return;
    }

    var fd = new FormData();
    var parsedCat = catId ? parseInt(catId, 10) : NaN;
    fd.append('category', (!isNaN(parsedCat) && parsedCat > 0) ? String(parsedCat) : '');
    if (remember) fd.append('remember', '1');
    var csrf = getCsrfToken();
    if (csrf) fd.append('csrfmiddlewaretoken', csrf);

    closeModal('quickCatModal');

    fetch('/expenses/' + expId + '/quick-category/', {
      method: 'POST',
      headers: {
        'X-Requested-With': 'XMLHttpRequest',
        'Accept': 'application/json',
        'X-CSRFToken': csrf,
      },
      body: fd,
    })
      .then(function (resp) {
        if (!resp.ok) throw new Error('Request failed');
        return resp.json();
      })
      .then(function (res) {
        if (!res || !res.ok) throw new Error((res && res.error) || 'Could not update category');
        var prevItem = data[String(expId)];
        var prevCatObj = prevItem && prevItem.category
          ? quickCategories.find(function (c) { return String(c.id) === String(prevItem.category); })
          : null;
        var prevKind = prevCatObj ? prevCatObj.kind : 'SPEND';
        var nextKind = res.category ? res.category.kind : 'SPEND';
        var kindChanged = prevKind !== nextKind;
        updateRowCategoryUI(expId, res.category, res.category_source, {
          clearTriage: !res.review_reason,
          stillNeedsReview: !!res.needs_review,
        });
        var hasMerchantFilter = new URLSearchParams(window.location.search).has('merchant');
        if (res.category) {
          var fb = formatRuleFeedback('Moved ' + (res.merchant || 'expense') + ' → ' + res.category.name, res);
          showToast(fb.msg, fb.level);
          if (res.learned_count > 0 || kindChanged || res.settled || hasMerchantFilter) {
            setTimeout(function () { window.location.reload(); }, 700);
          }
        } else {
          showToast('Cleared category on ' + (res.merchant || 'expense'), false);
          if (kindChanged || res.settled || hasMerchantFilter) {
            setTimeout(function () { window.location.reload(); }, 700);
          }
        }
      })
      .catch(function () {
        showToast('Could not save category. Please try again.', true);
      });
  }

  function startUpiExpenseTriage(id, evt) {
    if (evt) evt.stopPropagation();
    var row = document.querySelector('.exp-ledger-row[data-exp-id="' + parseInt(id, 10) + '"]');
    var remCb = row ? row.querySelector('[data-triage-remember]') : null;
    openQuickCat(id, evt, { triageMode: true, remember: !!(remCb && remCb.checked) });
  }

  function submitTriage(id, decision, catId, evt, rememberOverride) {
    if (evt) evt.stopPropagation();
    var expId = parseInt(id, 10);
    if (isNaN(expId) || expId <= 0) return;

    var row = document.querySelector('.exp-ledger-row[data-exp-id="' + expId + '"]');
    var remCb = row ? row.querySelector('[data-triage-remember]') : null;
    var remember = (typeof rememberOverride === 'boolean') ? rememberOverride : !!(remCb && remCb.checked);
    var csrf = getCsrfToken();

    var fd = new FormData();
    fd.append('decision', decision);
    if (catId) fd.append('category', String(parseInt(catId, 10)));
    if (remember) fd.append('remember', '1');
    if (csrf) fd.append('csrfmiddlewaretoken', csrf);

    var strip = row ? row.querySelector('[data-exp-triage-strip]') : null;
    if (strip) {
      strip.querySelectorAll('button').forEach(function (b) { b.disabled = true; });
    }

    var item = data[String(expId)];
    var triageUrl = safeExpenseUrl(item && item.triage_url, '/expenses/' + expId + '/triage/');
    fetch(triageUrl, {
      method: 'POST',
      headers: {
        'X-Requested-With': 'XMLHttpRequest',
        'Accept': 'application/json',
        'X-CSRFToken': csrf,
      },
      body: fd,
    })
      .then(function (resp) {
        if (!resp.ok) throw new Error('Triage failed');
        return resp.json();
      })
      .then(function (res) {
        if (!res || !res.ok) throw new Error((res && res.error) || 'Could not save choice');
        updateRowCategoryUI(expId, res.category, res.category_source, {
          clearTriage: true,
          stillNeedsReview: !!res.needs_review,
        });
        var base = decision === 'transfer'
          ? ('Marked ' + (res.merchant || 'payment') + ' as Transfer (excluded from spend)')
          : (res.category
            ? ('Marked ' + (res.merchant || 'payment') + ' as ' + res.category.name)
            : ('Marked ' + (res.merchant || 'payment') + ' as Expense'));
        var fb = formatRuleFeedback(base, res);
        showToast(fb.msg, fb.level);
        var hasMerchantFilter = new URLSearchParams(window.location.search).has('merchant');
        if (res.spend_changed || res.learned_count > 0 || res.settled || hasMerchantFilter) {
          setTimeout(function () { window.location.reload(); }, 700);
        }
      })
      .catch(function () {
        if (strip) {
          strip.querySelectorAll('button').forEach(function (b) { b.disabled = false; });
        }
        showToast('Could not save your choice. Please try again.', true);
      });
  }

  function submitModalTriage(decision) {
    if (!current || !current.id) return;
    var rem = $('expRemember');
    var remember = !!(rem && rem.checked);
    closeModal('expenseModal');
    submitTriage(current.id, decision, '', null, remember);
  }

  /* ── Bulk Selection & Actions ──────────────────────────────────── */

  function getRowCheckboxes() {
    return Array.prototype.slice.call(document.querySelectorAll('.exp-row-cb'));
  }

  function syncBulkBar() {
    var boxes = getRowCheckboxes();
    var checked = boxes.filter(function (cb) { return cb.checked; });
    var count = checked.length;
    var bar = $('expBulkBar');
    var fab = $('expMobileFab');
    var countEl = $('expBulkCount');
    var selAllBtn = $('expBulkSelectAllBtn');

    if (countEl) countEl.textContent = count + ' selected';
    if (selAllBtn) selAllBtn.textContent = (boxes.length > 0 && count === boxes.length) ? 'Deselect all' : 'Select all';

    if (bar) {
      bar.classList.toggle('hidden', !selectMode);
    }
    if (fab) {
      fab.classList.toggle('hidden', selectMode);
    }

    boxes.forEach(function (cb) {
      var row = cb.closest('.exp-ledger-row');
      if (row) row.classList.toggle('bg-primary/10', cb.checked);
    });
  }

  function toggleSelectMode(force) {
    selectMode = (typeof force === 'boolean') ? force : !selectMode;
    lastCheckedIndex = -1;
    var checks = document.querySelectorAll('.exp-bulk-check');
    checks.forEach(function (el) {
      el.classList.toggle('hidden', !selectMode);
      el.classList.toggle('flex', selectMode);
    });
    if (!selectMode) {
      getRowCheckboxes().forEach(function (cb) { cb.checked = false; });
    }
    var btn = $('expSelectModeBtn');
    var txt = $('expSelectModeTxt');
    var icon = $('expSelectModeIcon');
    if (btn) {
      btn.setAttribute('aria-pressed', String(selectMode));
      btn.classList.toggle('v-btn-primary', selectMode);
      btn.classList.toggle('v-btn-secondary', !selectMode);
    }
    if (txt) txt.textContent = selectMode ? 'Done' : 'Select';
    if (icon) icon.textContent = selectMode ? 'check' : 'checklist';
    syncBulkBar();
  }

  function toggleSelectAll() {
    var boxes = getRowCheckboxes();
    if (!boxes.length) return;
    var allChecked = boxes.every(function (cb) { return cb.checked; });
    boxes.forEach(function (cb) { cb.checked = !allChecked; });
    syncBulkBar();
  }

  function handleRowClick(evt, id) {
    if (selectMode) {
      var row = evt.currentTarget;
      var cb = row ? row.querySelector('.exp-row-cb') : null;
      if (cb) {
        var boxes = getRowCheckboxes();
        var idx = boxes.indexOf(cb);
        var nextState = !cb.checked;
        if (evt.shiftKey && lastCheckedIndex >= 0 && idx >= 0) {
          var start = Math.min(lastCheckedIndex, idx);
          var end = Math.max(lastCheckedIndex, idx);
          for (var i = start; i <= end; i++) {
            boxes[i].checked = nextState;
          }
        } else {
          cb.checked = nextState;
        }
        lastCheckedIndex = idx;
        syncBulkBar();
      }
      return;
    }
    open(id);
  }

  function submitBulk(action) {
    var checked = getRowCheckboxes().filter(function (cb) { return cb.checked; });
    if (!checked.length) {
      showToast('Select at least one transaction first.', true);
      return;
    }
    var ids = checked.map(function (cb) { return cb.value; });
    var form = $('expBulkForm');
    if (!form) return;

    if (action === 'categorise') {
      var catSel = $('expBulkCatSelect');
      if (!catSel || !catSel.value) {
        showToast('Choose a target category first.', true);
        if (catSel) catSel.focus();
        return;
      }
      $('expBulkCatInput').value = catSel.value;
    } else {
      $('expBulkCatInput').value = '';
    }

    $('expBulkActionInput').value = action;
    $('expBulkIdsInput').value = ids.join(',');

    if (action === 'delete') {
      var n = ids.length;
      confirmDelete(
        'expBulkForm',
        'Remove ' + n + ' selected transaction' + (n === 1 ? '' : 's') + '? Imported transactions will not re-appear on sync.'
      );
      return;
    }
    form.submit();
  }

  document.addEventListener('DOMContentLoaded', function () {
    var merchant = $('expMerchant');
    var category = $('expCategory');
    var amount = $('expAmount');
    if (merchant) merchant.addEventListener('input', syncRemember);
    if (category) category.addEventListener('change', syncRemember);
    if (amount) amount.addEventListener('input', syncManualSubHint);
    if ($('expDirDebit')) {
      $('expDirDebit').addEventListener('change', syncManualSubHint);
      $('expDirDebit').addEventListener('change', syncCashParkModalUI);
    }
    if ($('expDirCredit')) {
      $('expDirCredit').addEventListener('change', syncManualSubHint);
      $('expDirCredit').addEventListener('change', syncCashParkModalUI);
    }

    var quickSearch = $('quickCatSearch');
    if (quickSearch) {
      quickSearch.addEventListener('input', function () {
        renderQuickCatList(this.value);
      });
    }

    getRowCheckboxes().forEach(function (cb, idx) {
      cb.addEventListener('click', function (evt) {
        if (evt.shiftKey && lastCheckedIndex >= 0) {
          var boxes = getRowCheckboxes();
          var start = Math.min(lastCheckedIndex, idx);
          var end = Math.max(lastCheckedIndex, idx);
          for (var i = start; i <= end; i++) {
            boxes[i].checked = cb.checked;
          }
        }
        lastCheckedIndex = idx;
        syncBulkBar();
      });
    });

    document.addEventListener('keydown', function (evt) {
      var tag = (evt.target && evt.target.tagName) ? evt.target.tagName.toLowerCase() : '';
      var isEditing = tag === 'input' || tag === 'textarea' || tag === 'select' || (evt.target && evt.target.isContentEditable);
      var openDialog = document.querySelector('dialog[open]');

      if (evt.key === 'Escape' && !openDialog && selectMode) {
        toggleSelectMode(false);
        return;
      }
      if (isEditing || openDialog || evt.metaKey || evt.ctrlKey || evt.altKey) return;

      if (evt.key === '/') {
        var searchEl = $('expSearchInput');
        if (searchEl) {
          evt.preventDefault();
          searchEl.focus();
          searchEl.select();
        }
      } else if (evt.key === 'n' || evt.key === 'N') {
        if ($('expenseModal')) {
          evt.preventDefault();
          open();
        }
      }
    });

    var isEmi = $('expIsEmi');
    if (isEmi) {
      isEmi.addEventListener('change', function () {
        toggleEmi(this.checked);
      });
    }

    if (typeof Chart !== 'undefined') {
      var pace = readJson('expense-chart');
      if (pace && $('paceChart')) paceChart($('paceChart'), pace);
      var trend = readJson('expense-trend-chart');
      if (trend && $('trendChart')) trendChart($('trendChart'), trend);
      var year = readJson('expense-year-chart');
      if (year && $('yearChart')) yearChart($('yearChart'), year);

      function reRenderExpenseCharts() {
        var c = palette();
        if (_paceChartInstance) {
          var pDs = _paceChartInstance.data.datasets;
          if (pDs[0]) pDs[0].pointBorderColor = c.pointBorder;
          if (pDs[1]) pDs[1].borderColor = c.muted;
          if (_paceChartInstance.options.scales && _paceChartInstance.options.scales.x && _paceChartInstance.options.scales.x.ticks) {
            _paceChartInstance.options.scales.x.ticks.color = c.tick;
          }
          _paceChartInstance.update('none');
        }
        if (_trendChartInstance && _trendChartArgs) {
          var td = _trendChartArgs[1];
          var tDs = _trendChartInstance.data.datasets;
          if (tDs[0] && td && td.values) {
            tDs[0].backgroundColor = td.values.map(function (_, i) { return i === td.selected ? ORANGE : c.soft; });
          }
          if (tDs[1]) tDs[1].borderColor = c.muted;
          if (_trendChartInstance.options.scales && _trendChartInstance.options.scales.x && _trendChartInstance.options.scales.x.ticks) {
            _trendChartInstance.options.scales.x.ticks.color = c.tick;
          }
          _trendChartInstance.update('none');
        }
        if (_yearChartInstance) {
          var yDs = _yearChartInstance.data.datasets;
          yDs.forEach(function (ds) {
            if (ds.type === 'line') ds.borderColor = c.muted;
          });
          if (_yearChartInstance.options.plugins && _yearChartInstance.options.plugins.legend && _yearChartInstance.options.plugins.legend.labels) {
            _yearChartInstance.options.plugins.legend.labels.color = c.label;
          }
          if (_yearChartInstance.options.scales) {
            if (_yearChartInstance.options.scales.x && _yearChartInstance.options.scales.x.ticks) {
              _yearChartInstance.options.scales.x.ticks.color = c.tick;
            }
            if (_yearChartInstance.options.scales.y) {
              if (_yearChartInstance.options.scales.y.grid) _yearChartInstance.options.scales.y.grid.color = c.grid;
              if (_yearChartInstance.options.scales.y.ticks) _yearChartInstance.options.scales.y.ticks.color = c.tick;
            }
          }
          _yearChartInstance.update('none');
        }
      }
      window.addEventListener('vault:themechange', reRenderExpenseCharts);
    }

    var params = new URLSearchParams(window.location.search);
    if (params.get('add') === '1') open();
  });

  return {
    open: open,
    remove: remove,
    toggleEmi: toggleEmi,
    syncEmiPending: syncEmiPending,
    onManualSubChange: onManualSubChange,
    setYearChartMode: setYearChartMode,
    handleRowClick: handleRowClick,
    openQuickCat: openQuickCat,
    openFullFromQuickCat: openFullFromQuickCat,
    applyQuickCat: applyQuickCat,
    startUpiExpenseTriage: startUpiExpenseTriage,
    submitTriage: submitTriage,
    submitModalTriage: submitModalTriage,
    toggleSelectMode: toggleSelectMode,
    toggleSelectAll: toggleSelectAll,
    submitBulk: submitBulk,
  };
})();
