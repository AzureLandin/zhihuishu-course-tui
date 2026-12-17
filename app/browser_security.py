"""Visible human-verification signals on the shared-course pages."""

SHARED_CHALLENGE = r"""() => {
    const visible = element => {
        for (let node = element; node; node = node.parentElement) {
            const style = getComputedStyle(node);
            if (node.hidden || node.inert || node.getAttribute('aria-hidden') === 'true'
                || style.display === 'none' || ['hidden', 'collapse'].includes(style.visibility)
                || Number(style.opacity) === 0) return false;
        }
        const rect = element.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0 && rect.bottom > 0 && rect.right > 0
            && rect.top < innerHeight && rect.left < innerWidth;
    };
    const action = /拖动滑块|(?:请输入|请填写|获取|发送)验证码|请完成(?:安全|人机)?验证|请进行(?:安全|人机)验证/;
    const title = /^(?:安全验证|人机验证|验证码)$/;
    const widgets = '.nc-container, .geetest_panel, .yidun_popup';
    const selectors = '.el-dialog, .el-dialog__wrapper, .el-message-box, .el-overlay-dialog, [role="dialog"], '
        + '[class*="captcha" i], ' + widgets;
    for (const element of document.querySelectorAll(selectors)) {
        if (!visible(element)) continue;
        const lines = (element.innerText || '').split('\n').map(line => line.trim());
        if (lines.some(line => title.test(line) || action.test(line))) return 'captcha:可见验证提示';
        if (element.matches(widgets)
                && [...element.querySelectorAll('[role="slider"], .nc_iconfont, button, input')].some(visible)) {
            return 'captcha:可见验证控件';
        }
    }
    for (const frame of document.querySelectorAll('iframe')) {
        if (!visible(frame)) continue;
        const rect = frame.getBoundingClientRect();
        if (rect.width < 32 || rect.height < 24 || getComputedStyle(frame).pointerEvents === 'none') continue;
        const captions = [frame.title, frame.getAttribute('aria-label') || ''].map(text => text.trim());
        const src = URL.canParse(frame.src) ? new URL(frame.src) : null;
        const challengeEndpoint = /(?:^|[./_-])(?:captcha|geetest|yidun|nc)(?:[./_-]|$)/i;
        if (captions.some(caption => title.test(caption) || action.test(caption))
                || (src && challengeEndpoint.test(src.hostname + src.pathname))) {
            return 'captcha:可见验证框架';
        }
    }
    return null;
}"""
