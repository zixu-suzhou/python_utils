import html
from pathlib import Path

from .common import MODEL_LABELS, stats

LABELS = {'capture': '曝光（h110源戳）', 'view': '关键视图发布', 'pack_begin': '打包开始', 'pack_end': '打包结束',
          'image_send': '图像发送开始', 'image_receive': 'IPC最后视图收齐', 'group': '输入组就绪', 'dispatch': '推理调度',
          'model_pre_begin': '模型前处理开始', 'model_pre_end': '模型前处理结束', 'model_begin': 'OneModel推理开始',
          'model_end': 'OneModel推理结束', 'planner_begin': 'AI Planner推理开始', 'planner_end': 'AI Planner推理结束',
          'ready': '结构化结果就绪', 'send': '结果发送开始', 'receive': 'J6收齐', 'taken': 'J6取出待发结果',
          'decode_begin': 'J6解码开始', 'decode_end': 'J6解码结束', 'publish_begin': 'J6 port发布开始', 'publish_end': 'J6 port发布返回'}
MODE_LABELS = {'unoa': 'UNOA激活', 'lcc': 'LCC激活', 'inactive': '未激活运行参考', 'unqualified': '缺FCT，仅运行参考'}


def chain_label(kind, mode):
    name, expected = ('UNOA', 'unoa') if kind == 'trajectory' else ('LCC', 'lcc')
    return name + ('激活' if mode == expected else '支路运行参考（' + MODE_LABELS[mode] + '）')


def render(data, output):
    numeric = []

    def table(rows):
        body = []
        for label, metric in rows:
            cells = [label, str(metric['n']), *('—' if metric[k] is None else f'{metric[k]:.3f}' for k in ('mean_ms', 'max_ms', 'p95_ms', 'p99_ms'))]
            numeric.append(cells)
            body.append('<tr data-metric="1">' + ''.join('<td>' + html.escape(v) + '</td>' for v in cells) + '</tr>')
        return '<div class="scroll"><table><thead><tr>' + ''.join('<th>' + x + '</th>' for x in ('链路 / 阶段', 'N', 'mean', 'max', 'p95', 'p99')) + '</tr></thead><tbody>' + ''.join(body) + '</tbody></table></div>'

    def model_rows(summary):
        return [(prefix_label + label + ' · ' + phase_label, summary['local'][prefix + 'model.' + name + '.' + phase])
                for prefix, prefix_label in [('', ''), ('unqualified:', '独立本机耗时（缺J6终点） · ')]
                for name, label in MODEL_LABELS.items() for phase, phase_label in [('pre', '前处理'), ('run', '推理'), ('post', '后处理')]
                if prefix + 'model.' + name + '.' + phase in summary['local']]

    parts = ['<header><div class="eyebrow">PE2.0 · OFFLINE TIMING</div><h1>PE2.0 实车链路耗时报告</h1><p>单位 ms · N / mean / max / p95 / p99</p></header>']
    for number, group in enumerate(data['groups'], 1):
        summary, modes, debug = group['summary'], group['modes'], group['debug']
        group_label = group['vehicle'] + ' · ' + ('诊断分组（已从主统计排除）' if group['excluded'] else '主统计')
        parts.append('<section><h2>' + html.escape(group_label) + '</h2>')
        if group['excluded']:
            parts.append('<div class="notice">排除原因：' + html.escape(data['exclusion_reason']) + '</div>')
        headlines = [(chain_label(k, modes[k]) + ' · 曝光 → J6 ' + ('轨迹port返回' if k == 'trajectory' else '三路全部返回'), summary['totals'][k]) for k in ('trajectory', 'all_three')]
        parts.append(table(headlines) + f"<p>实际激活样本：UNOA {group['active_counts']['trajectory']}，LCC {group['active_counts']['all_three']}。</p></section>")
        parts.append('<section><h2>模型与后处理耗时</h2>' + table(model_rows(summary)) + '</section>')
        for kind, css in [('trajectory', 'unoa'), ('all_three', 'lcc')]:
            label = chain_label(kind, modes[kind])
            parts.append('<section class="' + css + '"><h2>' + html.escape(label) + ' · 链路分段</h2>')
            parts.append(table([('完整分段样本 · 总耗时', summary['complete_totals'][kind]), ('曝光（h110源戳） → IPC最后视图收齐', summary['ipc_arrival'][kind])]))
            parts.append(table([(' → '.join(LABELS.get(p, p) for p in stage.split('|')), value) for stage, value in summary['stages'][kind].items()]))
            parts.append(f"<p>有效J6总量 {summary['totals'][kind]['n']}，完整分段 {summary['detailed_counts'][kind]}。完整分段只使用同一齐备帧集合。</p></section>")
        parts.append('<section><h2>Debug 源序与完整性</h2>')
        missing = group['debug_missing']
        parts.append(f"<p>debug {debug['packets']}条；源戳回退 {debug['rollback_events']}次；重复key {debug['duplicate_keys']}；内部有轨迹缺debug {len(missing)}帧。</p>")
        parts.append('<p>状态：' + html.escape(str(debug['summary'])) + f"；collector_loss {debug['collector_loss_markers']}个marker，累计 {debug['collector_loss_sum']}。loss不等于业务漏帧数。</p>")
        coverage = '; '.join(name.replace('model.', '') + ': 缺' + str(item['missing_debug_keys']) for name, item in debug['model_stage_coverage'].items() if item['missing_debug_keys'])
        parts.append('<p>相对debug源key的timing缺口：' + html.escape(coverage or '未发现') + '</p>')
        parts.append(table([('trajectory.ready → debug header TX', debug['trajectory_ready_to_debug_tx'])]))
        if missing:
            parts.append('<ul>' + ''.join('<li>' + html.escape(r['window']) + ' · source=' + str(r['capture']) + '</li>' for r in missing) + '</ul>')
        parts.append('<p>缺可选send诊断不等于业务未发送；内部缺debug与录制边界差异分开统计，逐key证据保留在 evidence。</p></section>')
        parts.append('<section><h2>统计口径与覆盖</h2><p>起点为h110记录的曝光源戳；UNOA止于J6 PE轨迹sendChunk返回，LCC止于同源MOT/Static/OCC三路全部返回。PnP不在统计范围。</p><p>FCT用past-only middleware TX覆盖源戳至返回全区间，最大年龄/间隔200ms；UNOA为NOA=4，LCC为Lat=3且NOA≠4。推理耗时为模型调用入口至返回，包含运行时同步；分位数按逐帧整数ns计算后聚合，nearest-rank，不裁剪长尾。</p>')
        clocks = [w['clock'] for w in group['windows']]
        parts.append(f"<p>跨机因果检查：{sum(c['coherent'] for c in clocks)}/{len(clocks)}窗通过；不通过的窗不生成跨机分段。独立PTP offset/lock未随bag提供，不以无倒置宣称物理同步精度。</p></section>")
        parts.append('<section><h2>运行时模型身份</h2><div class="scroll"><table><thead><tr><th>模型</th><th>运行时MD5</th><th>版本</th><th>设备</th></tr></thead><tbody>')
        for model in group['models']:
            parts.append('<tr>' + ''.join('<td>' + html.escape(v or '—') + '</td>' for v in (MODEL_LABELS.get(model['name'], model['name']), model['md5'], model['version'], model['soc'])) + '</tr>')
        parts.append('</tbody></table></div><p>模型身份来自运行时debug，软件包元数据单独保存在manifest，不作为实际ELF证明。</p></section>')
        parts.append('<section><h2>逐包统计</h2>')
        for kind in ('trajectory', 'all_three'):
            parts.append(table([(w['window'] + ' · ' + chain_label(kind, modes[kind]), w['metrics'][kind]) for w in group['windows']]))
        parts.append('</section>')
    failed = [r for r in data['requests'] if r['status'] == 'failed']
    parts.append('<section><h2>输入与数据来源</h2>')
    for r in data['requests']:
        parts.append('<p>' + html.escape(r['input']) + '：' + html.escape(r['status']) + (' · ' + html.escape(r['error']) if r.get('error') else '') + '</p>')
    for item in data['inputs']:
        parts.append('<p>' + html.escape(Path(item['path']).name) + ' · ' + html.escape(item['coverage']) + '</p>')
    for a in data['associations']:
        parts.append('<p>incident ' + html.escape(a['requested_id']) + ' → ' + html.escape(a['package_id']) + ' · ' + html.escape(a['association']) + '</p>')
    parts.append('</section>')
    if failed:
        parts.insert(1, '<div class="notice">有输入未成功，报告只覆盖已列出的成功输入。</div>')
    style = (Path(__file__).resolve().parents[1] / 'templates' / 'style.css').read_text()
    style += '\np,li,.notice{overflow-wrap:anywhere}\n'
    page = '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>PE2.0链路耗时</title><style>' + style + '</style></head><body><main>' + ''.join(parts) + '</main></body></html>'
    (Path(output) / 'report.html').write_text(page)
    return numeric
