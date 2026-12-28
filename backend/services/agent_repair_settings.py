"""Bounded message-scoped repair preferences; never execution authorization."""
MASK_DRAW_STRATEGIES = ('fine', 'balanced', 'efficient')


def normalize(value):
    if not isinstance(value,dict):return None
    method=value.get('detection_method','ssim')
    if method not in ('absdiff','ssim','smart'):raise ValueError('Agent 检测方法无效')
    draw=value.get('mask_draw_strategy','balanced')
    if draw not in MASK_DRAW_STRATEGIES:raise ValueError('Agent 掩码绘制策略无效')
    result={'detection_method':method,'mask_draw_strategy':draw}
    for key,default in [('inspection_only',False),('tone_weight',True),('skip_completed',True)]:
        v=value.get(key,default)
        if type(v) is not bool:raise ValueError('Agent 设置须为布尔值：'+key)
        result[key]=v
    for key in ('classify_ssim', 'require_mss_land', 'confirm_before_start', 'auto_approve_mask'):
        if key in value:
            if type(value[key]) is not bool:
                raise ValueError('Agent 设置须为布尔值：'+key)
            result[key] = value[key]
    return result
