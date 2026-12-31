/* 个人空间（/me）渐进增强：批量浮层、局部更新、筛选自动提交。
   ------------------------------------------------------------------
   全部行为「有 JS 才生效」：无 JS / 无 fetch 时，表单照常整页提交并走服务端
   PRG 重定向，结果与改造前完全一致——脚本只在这些钩子上接管，不改服务端契约。

   判定成败一律读服务端 303 的最终地址（fetch 跟随重定向后的 response.url），
   与 base.html 里详情页 data-ajax-* 的做法同源，不去猜响应体。

   失败回退是一条硬约束：fetch 出错时必须退回浏览器原生提交，让服务端自己回显。
   任何「点了没反应」的静默失败都不允许——所以下面用一次性绕过标记处理回退，
   避免 requestSubmit 再次触发本监听器造成无限重试。
   ------------------------------------------------------------------ */
(function () {
    "use strict";

    var App = window.App || (window.App = {});

    function qsa(root, selector) {
        return Array.prototype.slice.call((root || document).querySelectorAll(selector));
    }

    function toast(message, type) {
        if (typeof App.toast === "function") App.toast(message, type || "ok");
    }

    function postForm(form, submitter) {
        /* FormData 构造器不会带上被点击的提交按钮键值，而标注 pill 的
           name=status 恰恰只存在于被点的那颗按钮上，必须手动补进请求体。 */
        var data = new FormData(form);
        if (submitter && submitter.name) data.append(submitter.name, submitter.value);
        return fetch(form.action, {
            method: "POST",
            body: new URLSearchParams(data),
            credentials: "same-origin",
            redirect: "follow",
        });
    }

    /* 回退原生提交：必须先恢复 disabled（HTML 提交算法遇到 disabled 的 submitter
       会直接 return，表现为「点了没反应」），并打一次性绕过标记防止本监听器再次接管。 */
    function fallbackSubmit(form, submitter) {
        qsa(form, "button").forEach(function (btn) { btn.disabled = false; });
        form.classList.remove("space-is-pending");
        form.setAttribute("data-space-bypass", "1");
        if (typeof form.requestSubmit === "function") {
            form.requestSubmit(submitter || undefined);
        } else if (submitter && submitter.name) {
            /* 老浏览器没有 requestSubmit：手动补一个隐藏域带上按钮键值再 submit() */
            var hidden = document.createElement("input");
            hidden.type = "hidden";
            hidden.name = submitter.name;
            hidden.value = submitter.value;
            form.appendChild(hidden);
            form.submit();
        } else {
            form.submit();
        }
    }

    /* ==================================================================
       一、批量浮层：勾选后才出现，实时显示已选数量
       模板里浮层默认可见（无 JS 时照常能用）；这里接管后先隐藏，勾选再浮出。
       ================================================================== */
    var batchState = null;

    var dock = document.getElementById("space-batch-form");
    if (dock) batchState = setupBatchDock(dock);

    function setupBatchDock(form) {
        var scope = document.querySelector("[data-space-batch-scope]") || document;
        var boxes = qsa(scope, "[data-space-batch-check]");
        var selectAll = form.querySelector("[data-space-select-all]");
        var countEl = form.querySelector("[data-space-batch-count]");
        var action = form.querySelector("[data-space-batch-action]");
        var status = form.querySelector('select[name="status"]');
        var submitBtn = form.querySelector('button[type="submit"]');

        if (!boxes.length) return null;

        function liveBoxes() {
            /* 局部移除会把卡片连同 checkbox 一起删掉，脱离文档的节点必须剔除，
               否则全选的分母虚高、永远勾不上，计数也会把已删的算进去。 */
            return boxes.filter(function (box) { return box.isConnected; });
        }

        function picked() {
            return liveBoxes().filter(function (box) { return box.checked; });
        }

        function sync() {
            var live = liveBoxes();
            var count = picked().length;
            form.hidden = count === 0;
            form.classList.toggle("space-batch-mode", count > 0);
            scope.classList.toggle("space-batch-mode", count > 0);
            if (countEl) {
                countEl.textContent = count > 0 ? "已选 " + count + " 部" : "批量操作";
            }
            if (submitBtn) submitBtn.disabled = count === 0;
            if (selectAll) {
                selectAll.checked = live.length > 0 && count === live.length;
                selectAll.indeterminate = count > 0 && count < live.length;
            }
            boxes.forEach(function (box) {
                var cell = box.closest(".space-fav-cell, .space-fav-row");
                if (cell) cell.classList.toggle("is-selected", box.checked);
            });
        }

        boxes.forEach(function (box) {
            box.addEventListener("change", sync);
        });

        if (selectAll) {
            selectAll.addEventListener("change", function () {
                liveBoxes().forEach(function (box) { box.checked = selectAll.checked; });
                sync();
            });
        }

        /* 「批量标注」时才需要选标注值；其余动作下拉禁用，避免误以为会生效 */
        function syncStatus() {
            if (action && status) status.disabled = action.value !== "mark";
        }
        if (action) {
            action.addEventListener("change", syncStatus);
            syncStatus();
        }

        /* 提交前校验：没勾选就不发请求（服务端也会拦，这里只是省一次往返） */
        form.addEventListener("submit", function (event) {
            if (picked().length === 0) {
                event.preventDefault();
                toast("请先勾选要处理的作品。", "err");
            }
        });

        sync();
        return { sync: sync };
    }

    /* ==================================================================
       二、局部更新：标注 / 清除标注 / 移出收藏 / 删除记录
       失败一律回退原生提交；成功后原地更新 DOM，不整页刷新。
       ================================================================== */
    document.addEventListener("submit", function (event) {
        var form = event.target;
        var kind = form.getAttribute && form.getAttribute("data-space-ajax");
        if (!kind) return;
        /* 正在走原生回退的那一次提交：放行，不再接管（否则会无限重试 fetch） */
        if (form.getAttribute("data-space-bypass") === "1") {
            form.removeAttribute("data-space-bypass");
            return;
        }
        if (typeof window.fetch !== "function" || !window.FormData) return;

        event.preventDefault();
        var submitter = event.submitter || null;
        var cell = form.closest(".space-fav-cell, .space-fav-row, .space-item");
        var buttons = qsa(form, "button");
        buttons.forEach(function (btn) { btn.disabled = true; });
        form.classList.add("space-is-pending");
        form.setAttribute("aria-busy", "true");

        postForm(form, submitter).then(function (resp) {
            if (!resp.ok) throw new Error("bad status " + resp.status);
            var url = resp.url || "";
            if (kind === "status") {
                if (url.indexOf("status_err") !== -1) {
                    toast("标注无效，请重新选择。", "err");
                    return;
                }
                if (url.indexOf("status_ok") === -1) throw new Error("unexpected redirect");
                applyStatus(form, submitter);
                toast("已标注为「" + ((submitter && submitter.dataset.statusLabel) || "所选状态") + "」。", "ok");
            } else if (kind === "clear") {
                if (url.indexOf("status_cleared") === -1) throw new Error("unexpected redirect");
                clearStatus(form, cell);
                toast("已清除标注，作品仍在收藏里。", "ok");
            } else if (kind === "remove" || kind === "remove-item") {
                /* 「标注找回」视图下取消收藏只是把作品移出收藏夹、标注仍在，
                   服务端会保留该行并换成「未在收藏夹 / 重新收藏」——这种情况不能删卡片，
                   直接回退整页提交让服务端渲染正确状态。 */
                if (url.indexOf("mark=kept") !== -1) throw new Error("keep row");
                if (!isRemoveSuccess(url)) throw new Error("unexpected redirect");
                removeCell(cell, kind);
            }
        }).catch(function () {
            fallbackSubmit(form, submitter);
        }).then(function () {
            buttons.forEach(function (btn) { btn.disabled = false; });
            form.classList.remove("space-is-pending");
            form.removeAttribute("aria-busy");
        });
    }, true);

    function isRemoveSuccess(url) {
        return url.indexOf("fav_removed") !== -1
            || url.indexOf("history_removed") !== -1;
    }

    function applyStatus(form, submitter) {
        /* pill 高亮挪到被点的那颗 */
        var pills = qsa(form, ".status-pill");
        pills.forEach(function (pill) {
            pill.classList.toggle("active", pill === submitter);
        });
        /* 卡片上的状态徽标同步（紧凑行与卡片视图各有一处）。
           模板里徽标始终渲染、未标注时 hidden，所以这里一定能找到节点。 */
        var cell = form.closest(".space-fav-cell, .space-fav-row");
        if (!cell) return;
        var label = (submitter && submitter.dataset.statusLabel) || "";
        var value = submitter ? submitter.value : "";
        qsa(cell, "[data-space-status-badge]").forEach(function (badge) {
            badge.textContent = label;
            badge.className = "space-badge " + statusBadgeClass(value);
            badge.hidden = !label;
        });
        ensureClearBtn(cell, form);
    }

    /* 与模板里的映射保持一致：看过 ok / 未看 muted / 想看 warn */
    function statusBadgeClass(value) {
        if (value === "seen") return "space-badge--ok";
        if (value === "unseen") return "space-badge--muted";
        return "space-badge--warn";
    }

    /* 首次标注后服务端才会渲染「清除标注」，这里补一个（与 PRG 下一屏一致）。
       action 从 status 表单推导：/contents/{id}/status → /contents/{id}/status/clear。
       早先漏设 action 会让表单 POST 到当前页面本身（405），首次标注后清除功能失效。 */
    function ensureClearBtn(cell, statusForm) {
        if (!cell || cell.querySelector("[data-space-ajax='clear']")) return;
        if (!statusForm.action) return;
        var clearAction = statusForm.action.replace(/\/status$/, "/status/clear");
        if (clearAction === statusForm.action) return; /* 推导不出来就不补，交给整页提交 */
        /* 插到 .space-fav-actions 里「取消收藏」之前，与服务端渲染的顺序一致——
           否则局部更新后的卡片和整页刷新后的卡片长得不一样。 */
        var holder = cell.querySelector(".space-fav-actions") || statusForm.parentNode;
        if (!holder) return;
        var wrap = document.createElement("form");
        wrap.method = "post";
        wrap.className = "m-0";
        wrap.action = clearAction;
        wrap.setAttribute("data-space-ajax", "clear");
        var nextInput = statusForm.querySelector('input[name="next"]');
        var hidden = document.createElement("input");
        hidden.type = "hidden";
        hidden.name = "next";
        hidden.value = nextInput ? nextInput.value : "";
        var btn = document.createElement("button");
        btn.className = "btn btn-link btn-sm text-muted p-0";
        btn.type = "submit";
        btn.textContent = "清除标注";
        wrap.appendChild(hidden);
        wrap.appendChild(btn);
        var removeForm = holder.querySelector("[data-space-ajax='remove']");
        if (removeForm && removeForm.parentNode === holder) {
            holder.insertBefore(wrap, removeForm);
        } else {
            holder.appendChild(wrap);
        }
    }

    function clearStatus(form, cell) {
        var statusForm = cell && cell.querySelector("[data-space-ajax='status']");
        if (statusForm) {
            qsa(statusForm, ".status-pill").forEach(function (pill) {
                pill.classList.remove("active");
            });
        }
        if (cell) {
            qsa(cell, "[data-space-status-badge]").forEach(function (badge) {
                badge.hidden = true;
                badge.textContent = "";
            });
        }
        /* 焦点别丢到 body：挪到同卡片的第一个标注 pill 上 */
        var nextFocus = statusForm && statusForm.querySelector(".status-pill");
        form.remove();
        if (nextFocus) nextFocus.focus();
    }

    function removeCell(cell, kind) {
        if (!cell) return;
        /* 淡出后移除：不给「已删除」留残影，也不需要整页刷新 */
        cell.classList.add("is-leaving");
        window.setTimeout(function () {
            /* 焦点别丢到 body：移到同组下一张卡片，找不到就移到这个 Tab 的标题 */
            var nextFocus = cell.nextElementSibling
                && cell.nextElementSibling.querySelector("a, button");
            cell.remove();
            if (batchState) batchState.sync(); /* 计数与全选状态要跟着实际卡片数走 */
            if (nextFocus) nextFocus.focus();
            toast(kind === "remove" ? "已移出收藏。" : "已删除该条记录。", "ok");
        }, 200);
    }

    /* ==================================================================
       三、筛选自动提交：下拉变化即提交，去掉「点筛选」这一步
       仅作用于标记了 data-space-autosubmit 的下拉，搜索框仍需回车/点按钮。
       折叠面板内的下拉不自动提交——提交会整页刷新、把面板状态冲掉，
       连改两项就得重开一次，键盘方向键还可能连续触发 change 中途跳转。
       ================================================================== */
    qsa(document, "[data-space-autosubmit]").forEach(function (select) {
        if (select.closest("details")) return;
        select.addEventListener("change", function () {
            var form = select.closest("form");
            if (!form) return;
            if (typeof form.requestSubmit === "function") form.requestSubmit();
            else form.submit();
        });
    });

    /* 打开「更多筛选」面板时，点面板外或按 Esc 自动收起（原生 details 不会自己收） */
    qsa(document, ".space-toolbar-more, .space-head-more").forEach(function (details) {
        var summary = details.querySelector("summary");
        document.addEventListener("click", function (event) {
            if (details.open && !details.contains(event.target)) details.open = false;
        });
        document.addEventListener("keydown", function (event) {
            if (event.key === "Escape" && details.open) {
                details.open = false;
                if (summary) summary.focus(); /* 焦点回到触发器，而不是丢到 body */
            }
        });
    });
})();
