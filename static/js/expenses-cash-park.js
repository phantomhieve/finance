/* Cash Park modal controller: tab switching, dynamic multi-split rows,
 * recurring due chips + placeholder guard, lot selector, close/reopen wiring,
 * and delegated [data-cp-open] triggers. Zero external dependencies. */
var CashPark = (function () {
  function $(id) { return document.getElementById(id); }

  function parseAmt(raw) {
    if (raw == null) return 0;
    var n = parseFloat(String(raw).replace(/,/g, '').trim());
    return (isFinite(n) && n > 0) ? n : 0;
  }

  function formatInr(val) {
    var n = Math.round(Number(val) || 0);
    return (n < 0 ? '−' : '') + '₹' + Math.abs(n).toLocaleString('en-IN');
  }

  function cleanAmtStr(val) {
    var num = parseAmt(val);
    if (!num) return '';
    return String(Math.round(num * 100) / 100).replace(/\.00$/, '');
  }

  function safeCloseUrl(url, fallback) {
    return (typeof url === 'string' && /^\/expenses\/\d+\/cash-park\/close\/$/.test(url)) ? url : fallback;
  }

  var state = {
    poolAvailable: 0,
    poolWithdrawn: 0,
    defaultDate: '',
    activeTab: 'allocate',
    activeRow: null,
    pendingPlaceholderSub: null,
  };

  function readModalMeta() {
    var modal = $('cashParkModal');
    if (!modal) return;
    state.poolAvailable = parseAmt(modal.dataset.available);
    state.poolWithdrawn = parseAmt(modal.dataset.totalWithdrawn);
    state.defaultDate = modal.dataset.defaultDate || new Date().toLocaleDateString('en-CA');
  }

  function getSplitRows() {
    var container = $('cpSplitRows');
    if (!container) return [];
    return Array.prototype.slice.call(container.querySelectorAll('[data-cp-split-row]'));
  }

  function getSelectedLotInfo() {
    var sel = $('cpWithdrawalSelect');
    if (!sel || !sel.value) {
      return {
        lotId: '',
        remaining: state.poolAvailable,
        label: 'Auto (FIFO — oldest lot first)',
      };
    }
    var opt = sel.options[sel.selectedIndex];
    return {
      lotId: sel.value,
      remaining: parseAmt(opt && opt.dataset ? opt.dataset.remaining : 0),
      label: (opt && opt.dataset && opt.dataset.label) ? opt.dataset.label : ('Lot #' + sel.value),
    };
  }

  function syncRowIndices() {
    var rows = getSplitRows();
    var multi = rows.length > 1;
    rows.forEach(function (row, idx) {
      var lbl = row.querySelector('[data-cp-row-label]');
      if (lbl) lbl.textContent = 'Split #' + (idx + 1);
      var rmBtn = row.querySelector('[data-cp-remove-row]');
      if (rmBtn) rmBtn.classList.toggle('hidden', !multi);
    });
    var hint = $('cpSplitCountHint');
    if (hint) hint.textContent = rows.length + (rows.length === 1 ? ' split' : ' splits');
  }

  function getFirstOpenLotRemaining() {
    var sel = $('cpWithdrawalSelect');
    if (!sel || sel.options.length < 2) return 0;
    var firstLot = sel.options[1];
    return parseAmt(firstLot && firstLot.dataset ? firstLot.dataset.remaining : 0);
  }

  function syncQuickChips() {
    var lot = getSelectedLotInfo();
    var lotBtn = $('cpQuickLotLeft');
    var poolBtn = $('cpQuickFullPool');
    var lotRem = lot.lotId ? lot.remaining : getFirstOpenLotRemaining();
    if (lotBtn) {
      var showLot = lotRem > 0;
      lotBtn.classList.toggle('hidden', !showLot);
      if (showLot) lotBtn.textContent = 'Lot Left (' + formatInr(lotRem) + ')';
    }
    if (poolBtn) {
      poolBtn.classList.toggle('hidden', state.poolAvailable <= 0);
      if (state.poolAvailable > 0) {
        poolBtn.textContent = 'Full Pool (' + formatInr(state.poolAvailable) + ')';
      }
    }
  }

  function syncSourceSelectorUI() {
    var lot = getSelectedLotInfo();
    var sumEl = $('cpSourceSummaryText');
    if (sumEl) sumEl.textContent = lot.label;
    var strictRow = $('cpStrictLotRow');
    var strictCb = $('cpStrictLotCb');
    if (strictRow) {
      strictRow.classList.toggle('hidden', !lot.lotId);
      strictRow.classList.toggle('flex', !!lot.lotId);
    }
    if (!lot.lotId && strictCb) strictCb.checked = false;
    var scopeBadge = $('cpAllocScopeBadge');
    if (scopeBadge) {
      scopeBadge.textContent = lot.lotId ? ('Lot · ' + formatInr(lot.remaining)) : 'FIFO Pool';
    }
    syncQuickChips();
  }

  function updateCounter() {
    var rows = getSplitRows();
    var total = 0;
    var nonZeroCount = 0;
    rows.forEach(function (row) {
      var amtEl = row.querySelector('[data-cp-field="amount"]');
      var v = parseAmt(amtEl ? amtEl.value : 0);
      if (v > 0) {
        total += v;
        nonZeroCount += 1;
      }
    });

    var pool = state.poolAvailable;
    var lot = getSelectedLotInfo();
    var strict = !!($('cpStrictLotCb') && $('cpStrictLotCb').checked && lot.lotId);
    var counterEl = $('cpAllocCounterText');
    var trackEl = $('cpAllocProgressTrack');
    var fillEl = $('cpAllocProgressFill');
    var warnEl = $('cpAllocOverWarn');
    var submitBtn = $('cpAllocateSubmitBtn');
    var submitTxt = $('cpAllocateSubmitText');

    var overPool = total > pool + 0.005;
    var overLot = !!(lot.lotId && total > lot.remaining + 0.005);
    var left = pool - total;

    if (counterEl) {
      if (overPool) {
        counterEl.textContent = 'Allocating ' + formatInr(total) + ' of ' + formatInr(pool) + ' · ' + formatInr(total - pool) + ' over pool';
      } else {
        counterEl.textContent = 'Allocating ' + formatInr(total) + ' of ' + formatInr(pool) + ' · ' + formatInr(Math.max(0, left)) + ' left';
      }
    }

    var pct = pool > 0 ? Math.min(100, Math.round((total / pool) * 100)) : 0;
    if (fillEl) fillEl.style.width = pct + '%';
    if (trackEl) {
      var hue = overPool || (strict && overLot) ? 350 : (pct >= 99 && total > 0 ? 155 : 38);
      trackEl.style.setProperty('--h', String(hue));
    }

    var blocked = false;
    if (warnEl) {
      warnEl.className = 'hidden text-xs font-medium leading-snug tabular-nums';
      warnEl.textContent = '';
      if (pool <= 0) {
        blocked = true;
      } else if (overPool) {
        blocked = true;
        warnEl.textContent = 'Exceeds available Cash Park balance by ' + formatInr(total - pool) + '. Lower the split amounts or add another cash lot.';
        warnEl.className = 'text-xs font-semibold leading-snug tabular-nums text-rose-400';
      } else if (strict && overLot) {
        blocked = true;
        warnEl.textContent = 'Exceeds selected lot by ' + formatInr(total - lot.remaining) + ' while strict mode is enabled.';
        warnEl.className = 'text-xs font-semibold leading-snug tabular-nums text-rose-400';
      } else if (overLot) {
        warnEl.textContent = 'Uses ' + formatInr(lot.remaining) + ' from selected lot + ' + formatInr(total - lot.remaining) + ' FIFO from next open lot.';
        warnEl.className = 'text-xs font-medium leading-snug tabular-nums text-sky-400';
      }
    }

    if (submitBtn) submitBtn.disabled = blocked;
    if (submitTxt) {
      if (nonZeroCount > 1) {
        submitTxt.textContent = 'Allocate ' + nonZeroCount + ' splits · ' + formatInr(total);
      } else if (total > 0) {
        submitTxt.textContent = 'Allocate ' + formatInr(total);
      } else {
        submitTxt.textContent = 'Allocate Cash';
      }
    }
  }

  function clearRowSubLink(row) {
    if (!row) return;
    var subInput = row.querySelector('[data-cp-field="sub_id"]');
    var subTag = row.querySelector('[data-cp-sub-tag]');
    var subNameEl = row.querySelector('[data-cp-sub-tag-name]');
    if (subInput) subInput.value = '';
    if (subNameEl) subNameEl.textContent = '';
    if (subTag) subTag.classList.add('hidden');
  }

  function setRowSubLink(row, subId, subName) {
    if (!row) return;
    var subInput = row.querySelector('[data-cp-field="sub_id"]');
    var subTag = row.querySelector('[data-cp-sub-tag]');
    var subNameEl = row.querySelector('[data-cp-sub-tag-name]');
    if (subInput) subInput.value = subId || '';
    if (subNameEl) subNameEl.textContent = subName || '';
    if (subTag) subTag.classList.toggle('hidden', !subId);
  }

  function bindSplitRow(row) {
    var amtEl = row.querySelector('[data-cp-field="amount"]');
    var merchEl = row.querySelector('[data-cp-field="merchant"]');
    var rmBtn = row.querySelector('[data-cp-remove-row]');
    var clearSubBtn = row.querySelector('[data-cp-clear-sub]');

    function markActive() { state.activeRow = row; }
    row.addEventListener('focusin', markActive);

    if (amtEl) amtEl.addEventListener('input', updateCounter);
    if (merchEl) merchEl.addEventListener('focus', markActive);
    if (rmBtn) {
      rmBtn.addEventListener('click', function () {
        removeSplitRow(row);
      });
    }
    if (clearSubBtn) {
      clearSubBtn.addEventListener('click', function () {
        clearRowSubLink(row);
      });
    }
  }

  function addSplitRow(prefill) {
    var container = $('cpSplitRows');
    var tmpl = $('cpSplitRowTemplate');
    if (!container || !tmpl) return null;
    var frag = document.importNode(tmpl.content, true);
    var row = frag.querySelector('[data-cp-split-row]');
    if (!row) return null;
    var dateEl = row.querySelector('[data-cp-field="date"]');
    if (dateEl && !dateEl.value) dateEl.value = state.defaultDate;

    container.appendChild(frag);
    bindSplitRow(row);
    if (prefill) applyPrefillToRow(row, prefill);
    state.activeRow = row;
    syncRowIndices();
    updateCounter();
    return row;
  }

  function applyPrefillToRow(row, prefill) {
    if (!row || !prefill) return;
    var merchEl = row.querySelector('[data-cp-field="merchant"]');
    var amtEl = row.querySelector('[data-cp-field="amount"]');
    var catEl = row.querySelector('[data-cp-field="category"]');
    var dateEl = row.querySelector('[data-cp-field="date"]');
    var notesEl = row.querySelector('[data-cp-field="notes"]');
    if (merchEl && prefill.merchant != null) merchEl.value = prefill.merchant;
    if (amtEl && prefill.amount != null) amtEl.value = cleanAmtStr(prefill.amount);
    if (catEl && prefill.categoryId != null) catEl.value = String(prefill.categoryId);
    if (dateEl && prefill.date) dateEl.value = prefill.date;
    if (notesEl && prefill.notes != null) notesEl.value = prefill.notes;
    setRowSubLink(row, prefill.subId || '', prefill.subName || '');
    updateCounter();
  }

  function removeSplitRow(row) {
    var rows = getSplitRows();
    if (rows.length <= 1) {
      // Clear single row instead of removing
      applyPrefillToRow(row, { merchant: '', amount: '', categoryId: '', notes: '', subId: '', subName: '' });
      return;
    }
    row.remove();
    var remaining = getSplitRows();
    if (state.activeRow === row) state.activeRow = remaining[remaining.length - 1] || null;
    syncRowIndices();
    updateCounter();
  }

  function findReusableRow() {
    var rows = getSplitRows();
    for (var i = 0; i < rows.length; i++) {
      var m = rows[i].querySelector('[data-cp-field="merchant"]');
      var a = rows[i].querySelector('[data-cp-field="amount"]');
      if (m && a && !m.value.trim() && !a.value.trim()) return rows[i];
    }
    return null;
  }

  function hidePlaceholderWarn() {
    state.pendingPlaceholderSub = null;
    var warn = $('cpPlaceholderWarn');
    if (warn) {
      warn.classList.add('hidden');
      warn.classList.remove('flex');
    }
  }

  function showPlaceholderWarn(sub) {
    state.pendingPlaceholderSub = sub;
    var warn = $('cpPlaceholderWarn');
    var txt = $('cpPlaceholderWarnText');
    if (txt) {
      txt.textContent = sub.name + ' already has a manual cash entry this month — link that existing entry in Link Cash to avoid double-counting.';
    }
    if (warn) {
      warn.classList.remove('hidden');
      warn.classList.add('flex');
    }
  }

  function fillSplitFromSub(sub) {
    var target = findReusableRow();
    var prefill = {
      merchant: sub.name,
      amount: sub.amount,
      categoryId: sub.categoryId,
      subId: sub.id,
      subName: sub.name,
    };
    if (target) {
      applyPrefillToRow(target, prefill);
      state.activeRow = target;
    } else {
      addSplitRow(prefill);
    }
    hidePlaceholderWarn();
  }

  function handleQuickAmount(kind) {
    var rows = getSplitRows();
    var target = (state.activeRow && document.body.contains(state.activeRow))
      ? state.activeRow
      : (rows[rows.length - 1] || null);
    if (!target) target = addSplitRow();
    if (!target) return;

    var otherSum = 0;
    rows.forEach(function (r) {
      if (r === target) return;
      var a = r.querySelector('[data-cp-field="amount"]');
      otherSum += parseAmt(a ? a.value : 0);
    });

    var val = 0;
    if (kind === 'lot_left') {
      var lot = getSelectedLotInfo();
      var targetLotRem = lot.lotId ? lot.remaining : getFirstOpenLotRemaining();
      val = Math.max(0, targetLotRem - otherSum);
      if (val <= 0) val = targetLotRem;
    } else if (kind === 'full_pool') {
      val = Math.max(0, state.poolAvailable - otherSum);
      if (val <= 0) val = state.poolAvailable;
    } else {
      val = parseAmt(kind);
    }

    var amtEl = target.querySelector('[data-cp-field="amount"]');
    if (amtEl) amtEl.value = cleanAmtStr(val);
    updateCounter();

    var merchEl = target.querySelector('[data-cp-field="merchant"]');
    if (merchEl && !merchEl.value.trim() && window.innerWidth >= 1024) {
      merchEl.focus();
    }
  }

  function switchTab(tab) {
    var valid = tab === 'link' || tab === 'add-lot' ? tab : 'allocate';
    state.activeTab = valid;

    var modal = $('cashParkModal');
    if (!modal) return;
    modal.querySelectorAll('[data-cp-tab]').forEach(function (btn) {
      var active = btn.dataset.cpTab === valid;
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
      btn.classList.toggle('bg-base-100', active);
      btn.classList.toggle('text-primary', active);
      btn.classList.toggle('shadow-xs', active);
      btn.classList.toggle('font-bold', active);
      btn.classList.toggle('opacity-70', !active);
    });
    modal.querySelectorAll('[data-cp-panel]').forEach(function (panel) {
      var active = panel.dataset.cpPanel === valid;
      panel.classList.toggle('hidden', !active);
      panel.classList.toggle('flex', active);
    });

    if (window.innerWidth >= 1024) {
      setTimeout(function () {
        if (valid === 'add-lot') {
          var lotAmt = $('cpAddLotAmount');
          if (lotAmt) lotAmt.focus();
        } else if (valid === 'allocate') {
          var rows = getSplitRows();
          var firstMerch = rows[0] ? rows[0].querySelector('[data-cp-field="merchant"]') : null;
          if (firstMerch && !firstMerch.value.trim()) firstMerch.focus();
        }
      }, 50);
    }
  }

  function syncLinkWithdrawals(lotId) {
    var modal = $('cashParkModal');
    if (!modal) return;
    modal.querySelectorAll('input[data-cp-link-withdrawal]').forEach(function (inp) {
      inp.value = lotId || '';
    });
  }

  function syncCloseRemainderForm() {
    var sel = $('cpCloseLotSelect');
    var form = $('cpCloseRemainderForm');
    var amtInp = $('cpCloseAmountInput');
    var reopenBtn = $('cpReopenLotBtn');
    if (!sel || !form) return;

    var opt = sel.options[sel.selectedIndex];
    if (!opt) return;
    var lotId = parseInt(opt.value, 10);
    var tmpl = form.dataset.closeUrlTemplate || '/expenses/0/cash-park/close/';
    var fallback = (!isNaN(lotId) && lotId > 0) ? tmpl.replace('/0/', '/' + lotId + '/') : tmpl;
    form.action = safeCloseUrl(opt.dataset ? opt.dataset.closeUrl : '', fallback);

    var rem = parseAmt(opt.dataset ? opt.dataset.remaining : 0);
    var closed = parseAmt(opt.dataset ? opt.dataset.closed : 0);
    if (amtInp) {
      amtInp.placeholder = rem > 0 ? ('Blank = full remainder (' + formatInr(rem) + ')') : 'Blank = full remainder';
    }
    if (reopenBtn) {
      reopenBtn.classList.toggle('hidden', closed <= 0);
    }
  }

  function highlightLinkableExpense(expenseId) {
    if (!expenseId) return;
    var row = document.querySelector('#cpPanelLink [data-cp-linkable-id="' + parseInt(expenseId, 10) + '"]');
    if (!row) return;
    row.scrollIntoView({ behavior: 'smooth', block: 'center' });
    row.classList.add('bg-amber-500/15', 'ring-1', 'ring-amber-400/50');
    setTimeout(function () {
      row.classList.remove('bg-amber-500/15', 'ring-1', 'ring-amber-400/50');
    }, 2400);
  }

  function open(opts) {
    var modal = $('cashParkModal');
    if (!modal) return;
    readModalMeta();
    hidePlaceholderWarn();

    var cfg = (typeof opts === 'string') ? { tab: opts } : (opts || {});
    var tab = cfg.tab || 'allocate';
    var lotId = cfg.lotId ? String(cfg.lotId) : '';

    var wSel = $('cpWithdrawalSelect');
    if (wSel) {
      wSel.value = lotId;
      if (wSel.value !== lotId) wSel.value = '';
    }
    var lSel = $('cpLinkLotSelect');
    if (lSel) {
      lSel.value = lotId;
      if (lSel.value !== lotId) lSel.value = '';
      syncLinkWithdrawals(lSel.value);
    } else {
      syncLinkWithdrawals(lotId);
    }
    var cSel = $('cpCloseLotSelect');
    if (cSel && lotId) {
      cSel.value = lotId;
      if (cSel.value !== lotId && cSel.options.length) cSel.selectedIndex = 0;
      syncCloseRemainderForm();
    }

    var rows = getSplitRows();
    if (!rows.length) addSplitRow();
    state.activeRow = getSplitRows()[0] || null;
    syncRowIndices();
    syncSourceSelectorUI();
    updateCounter();
    switchTab(tab);

    if (typeof openModal === 'function') {
      openModal('cashParkModal');
    } else if (typeof modal.showModal === 'function') {
      modal.showModal();
    }
  }

  function openChildExpense(expenseId, txnDateIso) {
    var id = parseInt(expenseId, 10);
    if (isNaN(id) || id <= 0) return;
    var payloadEl = $('expense-data');
    var hasLocal = false;
    if (payloadEl) {
      try {
        var map = JSON.parse(payloadEl.textContent);
        hasLocal = !!(map && Object.prototype.hasOwnProperty.call(map, String(id)));
      } catch (e) {
        hasLocal = false;
      }
    }
    if (hasLocal && window.Expenses && typeof window.Expenses.open === 'function') {
      window.Expenses.open(id);
      return;
    }
    if (typeof txnDateIso === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(txnDateIso)) {
      window.location.href = '/expenses/?m=' + encodeURIComponent(txnDateIso.slice(0, 7));
    }
  }

  var initialized = false;

  function init() {
    if (initialized) return;
    var modal = $('cashParkModal');
    if (!modal) return;
    initialized = true;
    readModalMeta();

    // Bind initial server-rendered split rows
    getSplitRows().forEach(bindSplitRow);
    state.activeRow = getSplitRows()[0] || null;
    syncRowIndices();
    syncSourceSelectorUI();
    syncCloseRemainderForm();
    updateCounter();

    // Tab buttons & in-modal tab switcher buttons
    modal.querySelectorAll('[data-cp-tab]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        switchTab(btn.dataset.cpTab);
      });
    });
    modal.querySelectorAll('[data-cp-switch-tab]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        switchTab(btn.dataset.cpSwitchTab);
      });
    });

    // Add split button
    var addBtn = $('cpAddSplitBtn');
    if (addBtn) {
      addBtn.addEventListener('click', function () {
        var row = addSplitRow();
        if (row && window.innerWidth >= 1024) {
          var m = row.querySelector('[data-cp-field="merchant"]');
          if (m) m.focus();
        }
      });
    }

    // Recurring bill chips
    modal.querySelectorAll('[data-cp-sub-chip]').forEach(function (chip) {
      chip.addEventListener('click', function () {
        var sub = {
          id: chip.dataset.subId || '',
          name: chip.dataset.subName || '',
          categoryId: chip.dataset.subCat || '',
          amount: chip.dataset.subAmount || '',
          hasPlaceholder: chip.dataset.subHasPlaceholder === '1',
          placeholderId: chip.dataset.subPlaceholderId || '',
        };
        if (sub.hasPlaceholder) {
          showPlaceholderWarn(sub);
        } else {
          fillSplitFromSub(sub);
        }
      });
    });

    var jumpBtn = $('cpPlaceholderJumpBtn');
    if (jumpBtn) {
      jumpBtn.addEventListener('click', function () {
        var targetId = state.pendingPlaceholderSub ? state.pendingPlaceholderSub.placeholderId : '';
        hidePlaceholderWarn();
        switchTab('link');
        if (targetId) {
          setTimeout(function () { highlightLinkableExpense(targetId); }, 60);
        }
      });
    }

    var proceedBtn = $('cpPlaceholderProceedBtn');
    if (proceedBtn) {
      proceedBtn.addEventListener('click', function () {
        if (state.pendingPlaceholderSub) {
          fillSplitFromSub(state.pendingPlaceholderSub);
        } else {
          hidePlaceholderWarn();
        }
      });
    }

    // Quick amount chips
    modal.querySelectorAll('[data-cp-quick-amt]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        handleQuickAmount(btn.dataset.cpQuickAmt);
      });
    });

    // Source lot selectors
    var wSel = $('cpWithdrawalSelect');
    if (wSel) {
      wSel.addEventListener('change', function () {
        syncSourceSelectorUI();
        updateCounter();
      });
    }
    var strictCb = $('cpStrictLotCb');
    if (strictCb) strictCb.addEventListener('change', updateCounter);

    var lSel = $('cpLinkLotSelect');
    if (lSel) {
      lSel.addEventListener('change', function () {
        syncLinkWithdrawals(lSel.value);
      });
    }

    // Close / Reopen remainder controls
    var cSel = $('cpCloseLotSelect');
    if (cSel) cSel.addEventListener('change', syncCloseRemainderForm);

    var closeSubmitBtn = $('cpCloseLotSubmitBtn');
    if (closeSubmitBtn) {
      closeSubmitBtn.addEventListener('click', function () {
        var act = $('cpCloseActionInput');
        if (act) act.value = 'close';
      });
    }

    var reopenBtn = $('cpReopenLotBtn');
    if (reopenBtn) {
      reopenBtn.addEventListener('click', function () {
        var act = $('cpCloseActionInput');
        var amt = $('cpCloseAmountInput');
        var form = $('cpCloseRemainderForm');
        if (act) act.value = 'reopen';
        if (amt) amt.value = '';
        if (form) form.submit();
      });
    }

    // Allocate form client-side sanity check
    var allocForm = $('cpAllocateForm');
    if (allocForm) {
      allocForm.addEventListener('submit', function (evt) {
        updateCounter();
        var submitBtn = $('cpAllocateSubmitBtn');
        if (submitBtn && submitBtn.disabled) {
          evt.preventDefault();
          evt.stopPropagation();
        }
      });
    }

    // Delegated listener for any [data-cp-open] button across the page.
    // Registered in capture phase so buttons inside onclick="event.stopPropagation()"
    // row strips (e.g. [data-exp-cp-strip]) still open the modal without triggering
    // the parent ledger row's click handler.
    document.addEventListener('click', function (evt) {
      var trigger = evt.target && evt.target.closest ? evt.target.closest('[data-cp-open]') : null;
      if (!trigger) return;
      evt.preventDefault();
      evt.stopPropagation();
      var insideExpenseModal = trigger.closest('#expenseModal');
      if (insideExpenseModal && typeof closeModal === 'function') {
        closeModal('expenseModal');
      }
      open({
        tab: trigger.dataset.cpOpen || 'allocate',
        lotId: trigger.dataset.cpLotId || '',
        lotRemaining: trigger.dataset.cpLotRemaining || '',
      });
    }, true);

    // Delegated listener for allocation child chips (capture phase for same reason).
    document.addEventListener('click', function (evt) {
      var chip = evt.target && evt.target.closest ? evt.target.closest('[data-cp-child-expense]') : null;
      if (!chip) return;
      evt.preventDefault();
      evt.stopPropagation();
      openChildExpense(chip.dataset.cpChildExpense, chip.dataset.cpChildDate || '');
    }, true);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }

  return {
    open: open,
    switchTab: switchTab,
    addSplitRow: addSplitRow,
    openChildExpense: openChildExpense,
  };
})();
