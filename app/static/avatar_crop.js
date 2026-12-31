/* 头像本地裁剪压缩（渐进增强，原生实现不引第三方裁剪库）：
   - 选图后本地解码预览，1:1 拖动 + 滑块/滚轮缩放，圆圈内为站点实际显示范围；
   - 确认后用 Canvas 输出 512×512 WebP（质量 0.88，不支持 WebP 编码的旧 Safari 自动落 PNG）再提交原表单；
   - 上传前请求体只有几十 KB，天然绕开原图 10MB 上限与线上 Nginx 默认 1MB 请求体拦截；
   - 无 JS / 本地压缩异常 / 用户点「直接上传原图」时，退回原生表单提交走服务端兜底。 */
(function () {
    "use strict";

    function init() {
        var form = document.querySelector(".space-avatar-form");
        if (!form) return;
        var input = form.querySelector(".space-avatar-file");
        var modalEl = document.getElementById("avatar-crop-modal");
        if (!input || !modalEl) return;
        /* 挂到 body 直属节点下：Bootstrap 把 backdrop 追加到 body，若 modal 留在带 z-index/transform
           的卡片容器内，局部层叠上下文会让 backdrop 盖住弹窗本体并拦截点击。 */
        if (modalEl.parentElement !== document.body) document.body.appendChild(modalEl);

        var stage = document.getElementById("avatar-crop-stage");
        var canvas = document.getElementById("avatar-crop-canvas");
        var zoomSlider = document.getElementById("avatar-crop-zoom");
        var zoomLabel = document.getElementById("avatar-crop-zoom-label");
        var hint = document.getElementById("avatar-crop-hint");
        var editorBox = document.getElementById("avatar-crop-editor");
        var decodeBox = document.getElementById("avatar-crop-decode-error");
        var decodeText = document.getElementById("avatar-crop-decode-text");
        var confirmBtn = document.getElementById("avatar-crop-confirm");
        var directBtn = document.getElementById("avatar-crop-direct");

        var maxBytes = parseInt(form.getAttribute("data-avatar-max-bytes") || "10485760", 10) || 10485760;
        var STAGE = 320;          /* 预览逻辑坐标边长（与 canvas 像素宽高比解耦） */
        var OUTPUT = 512;         /* 与 media.AVATAR_SIZE 一致 */

        var sourceImg = null;
        var objectUrl = null;
        var minScale = 1;
        var scale = 1;
        var offsetX = 0;
        var offsetY = 0;
        var percent = 100;
        var fallbackMode = false;
        var submitted = false;
        var dragState = null;
        var modalInstance = null;

        function getModal() {
            if (!window.bootstrap) return null;
            if (!modalInstance) modalInstance = window.bootstrap.Modal.getOrCreateInstance(modalEl);
            return modalInstance;
        }

        function clamp(value, lo, hi) {
            return Math.max(lo, Math.min(hi, value));
        }

        function releaseObjectUrl() {
            if (objectUrl) {
                try { URL.revokeObjectURL(objectUrl); } catch (e) { /* ignore */ }
                objectUrl = null;
            }
        }

        function clampOffsets() {
            if (!sourceImg) return;
            var dispW = sourceImg.naturalWidth * scale;
            var dispH = sourceImg.naturalHeight * scale;
            var maxX = Math.max(0, (dispW - STAGE) / 2);
            var maxY = Math.max(0, (dispH - STAGE) / 2);
            offsetX = clamp(offsetX, -maxX, maxX);
            offsetY = clamp(offsetY, -maxY, maxY);
        }

        function currentDrawRect() {
            var dispW = sourceImg.naturalWidth * scale;
            var dispH = sourceImg.naturalHeight * scale;
            return {
                x: (STAGE - dispW) / 2 + offsetX,
                y: (STAGE - dispH) / 2 + offsetY,
                w: dispW,
                h: dispH
            };
        }

        function drawPreview() {
            var ctx = canvas.getContext("2d");
            var ratio = canvas.width / STAGE;
            ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
            ctx.clearRect(0, 0, STAGE, STAGE);
            if (!sourceImg || fallbackMode) return;
            var r = currentDrawRect();
            ctx.drawImage(sourceImg, r.x, r.y, r.w, r.h);
        }

        function applyPercent(nextPercent, anchorScale) {
            percent = clamp(nextPercent, 100, 800);
            zoomSlider.value = String(Math.round(percent));
            zoomLabel.textContent = Math.round(percent) + "%";
            var prevScale = scale;
            scale = minScale * (percent / 100);
            if (anchorScale !== false && prevScale > 0) {
                offsetX *= scale / prevScale;
                offsetY *= scale / prevScale;
            }
            clampOffsets();
            drawPreview();
        }

        function setMode(decodeFailed, file) {
            fallbackMode = decodeFailed;
            editorBox.classList.toggle("d-none", decodeFailed);
            decodeBox.classList.toggle("d-none", !decodeFailed);
            confirmBtn.classList.toggle("d-none", decodeFailed);
            directBtn.classList.toggle("d-none", !decodeFailed);
            if (decodeFailed) {
                var name = (file && file.name ? file.name : "").toLowerCase();
                var isHeic = /\.hei[cf]$/.test(name) || (file && /hei[cf]/i.test(file.type || ""));
                decodeText.textContent = isHeic
                    ? "这是一张 iPhone HEIC 格式照片：Safari 可以直接裁剪压缩上传，当前浏览器不能解码 HEIC。"
                    : "这张文件可能不是受支持的图片（支持 JPEG / PNG / WebP / GIF / AVIF / BMP），或文件头损坏。";
            }
        }

        function submitOriginalFile() {
            submitted = true;
            var modal = getModal();
            if (modal) modal.hide();
            if (typeof form.requestSubmit === "function") form.requestSubmit();
            else form.submit();
        }

        input.addEventListener("change", function () {
            var file = input.files && input.files[0];
            if (!file) return;
            releaseObjectUrl();

            if (file.size > maxBytes) {
                var maxMb = (maxBytes / (1024 * 1024)).toFixed(1).replace(/\.0$/, "");
                if (window.App && window.App.toast) {
                    window.App.toast("原图超过 " + maxMb + "MB，请先用系统工具压缩一下再选", "err");
                }
                input.value = "";
                return;
            }

            sourceImg = null;
            submitted = false;
            try {
                objectUrl = URL.createObjectURL(file);
            } catch (err) {
                submitOriginalFile();
                return;
            }
            var candidate = new Image();
            candidate.onload = function () {
                if (!candidate.naturalWidth || !candidate.naturalHeight) {
                    setMode(true, file);
                } else {
                    sourceImg = candidate;
                    minScale = Math.max(STAGE / candidate.naturalWidth, STAGE / candidate.naturalHeight);
                    scale = minScale;
                    offsetX = 0;
                    offsetY = 0;
                    setMode(false, file);
                    applyPercent(100, false);
                    if (hint) hint.textContent = "将在浏览器本地压缩为 512×512 高清头像（透明背景保留），原图不整包上传。";
                }
                var modal = getModal();
                if (modal) modal.show();
                else submitOriginalFile();
            };
            candidate.onerror = function () {
                setMode(true, file);
                var modal = getModal();
                if (modal) modal.show();
            };
            candidate.src = objectUrl;
        });

        /* 拖动位置（Pointer Events 同时兼容鼠标、触屏与触控笔） */
        stage.addEventListener("pointerdown", function (event) {
            if (!sourceImg || fallbackMode) return;
            if (event.pointerType === "mouse" && event.button !== 0) return;
            dragState = { x: event.clientX, y: event.clientY, ox: offsetX, oy: offsetY };
            stage.classList.add("is-dragging");
            try { stage.setPointerCapture(event.pointerId); } catch (e) { /* ignore */ }
            event.preventDefault();
        });
        stage.addEventListener("pointermove", function (event) {
            if (!dragState || !sourceImg) return;
            var rect = stage.getBoundingClientRect();
            var factor = rect.width > 0 ? STAGE / rect.width : 1;
            offsetX = dragState.ox + (event.clientX - dragState.x) * factor;
            offsetY = dragState.oy + (event.clientY - dragState.y) * factor;
            clampOffsets();
            drawPreview();
        });
        function endDrag() {
            dragState = null;
            stage.classList.remove("is-dragging");
        }
        stage.addEventListener("pointerup", endDrag);
        stage.addEventListener("pointercancel", endDrag);

        zoomSlider.addEventListener("input", function () {
            applyPercent(parseFloat(zoomSlider.value) || 100);
        });
        stage.addEventListener("wheel", function (event) {
            if (!sourceImg || fallbackMode) return;
            event.preventDefault();
            applyPercent(percent + (event.deltaY < 0 ? 8 : -8));
        }, { passive: false });

        confirmBtn.addEventListener("click", function () {
            if (!sourceImg) return;
            try {
                var r = currentDrawRect();
                var srcSide = STAGE / scale;
                var srcX = clamp(-r.x / scale, 0, Math.max(0, sourceImg.naturalWidth - srcSide));
                var srcY = clamp(-r.y / scale, 0, Math.max(0, sourceImg.naturalHeight - srcSide));

                var out = document.createElement("canvas");
                out.width = OUTPUT;
                out.height = OUTPUT;
                var octx = out.getContext("2d");
                octx.imageSmoothingEnabled = true;
                octx.imageSmoothingQuality = "high";
                octx.drawImage(sourceImg, srcX, srcY, srcSide, srcSide, 0, 0, OUTPUT, OUTPUT);

                function replaceFileAndSubmit(blob) {
                    if (!blob) {
                        submitOriginalFile();
                        return;
                    }
                    var ext = blob.type === "image/webp" ? "webp" : "png";
                    var dt;
                    try {
                        dt = new DataTransfer();
                        dt.items.add(new File([blob], "avatar." + ext, { type: blob.type }));
                        input.files = dt.files;
                    } catch (err) {
                        /* 极老浏览器不支持改写 input.files：回退服务端直传 */
                        submitOriginalFile();
                        return;
                    }
                    if (hint) hint.textContent = "已压缩为 " + OUTPUT + "×" + OUTPUT + "（约 " + Math.max(1, Math.round(blob.size / 1024)) + " KB），正在上传…";
                    confirmBtn.disabled = true;
                    submitted = true;
                    var modal = getModal();
                    if (modal) modal.hide();
                    if (typeof form.requestSubmit === "function") form.requestSubmit();
                    else form.submit();
                    setTimeout(function () { confirmBtn.disabled = false; }, 4000);
                }

                /* Safari <17 不支持 toBlob('image/webp') 时会静默回 PNG，两者后端都能收 */
                out.toBlob(function (blob) {
                    if (!blob) out.toBlob(replaceFileAndSubmit, "image/png");
                    else replaceFileAndSubmit(blob);
                }, "image/webp", 0.88);
            } catch (err) {
                if (window.App && window.App.toast) {
                    window.App.toast("浏览器本地压缩失败，已改为原图上传", "info");
                }
                submitOriginalFile();
            }
        });

        directBtn.addEventListener("click", function () {
            submitOriginalFile();
        });

        modalEl.addEventListener("hidden.bs.modal", function () {
            if (!submitted) input.value = "";
            submitted = false;
            sourceImg = null;
            releaseObjectUrl();
        });

        window.addEventListener("beforeunload", releaseObjectUrl);
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
