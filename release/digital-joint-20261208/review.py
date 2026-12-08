"""Revise the installed two-section prompt without replacing other live rules."""
import ast
import json


def revise(source):
    changes = {
        "一、审查结论：按第二部分八个固定检查项计数": (
            "一、审查结论：按独立问题计数。先写“不符合N项”，再按需写“无法判断M项（待核实）”。"
            "每行一个编号、一个问题，每条点名所涉项目文件（使用实际文件名或明确材料名，如《技术委托要求》）；"
            "跨文件问题同时点名两份文件。材料缺失时写应提供的材料名，不编造文件名。"
            "一个检查项中有多个独立问题时逐条列出，不用分号合并；同一个问题跨检查项只计一次。"
            "各组数量等于该组实际列出的独立问题条数，可以与明细行数不同。两类均为零只写“不符合0项”。"
        ),
        "生成Markdown前先自查：八项逐一判定": (
            "生成Markdown前核齐八项。对照项目提交清单并阅读全文，包括附件和合并扫描件，区分缺件与已提交但不可读。"
            "确认未提交预算下达通知时列“不符合：《预算下达通知》：预算文件缺失”，不重复列作无法判断。"
            "已提交但只有文本、缺少原始图像时，列“无法判断：《预算下达通知》：缺少原图，无法判断应签约主体”；"
            "有原图但被遮挡或不清时如实写无法辨认的内容。材料无法打开或归属不明不能直接断言缺件。"
        ),
        "对照技术委托要求、立项审批页和预算下达通知。以预算下达通知文件头": (
            "对照技术委托要求、立项审批页和预算下达通知，以预算通知原件首页发文组织的全称为应签约主体，"
            "不取财务部门、收文单位或抄送单位。此为业务口径。项目材料确实缺少预算通知即判预算文件缺失、不符合。"
            "技术委托要求与立项审批页列名不同，是另一独立问题：列明两份文件及各自组织名称；"
            "预算原件能确定应签主体且与委托要求不符，列不符合；仅能确认两处写法不同而无法判断应签主体，"
            "单列无法判断并注明待核实，不猜测哪方有误。只记录本项目实际发现的问题。"
        ),
        "请核实签约主体与预算下达通知文件头": "请补充或核对《预算下达通知》原件，按发文组织全称核实签约主体。",
        "本项目技术委托要求书＋立项审批页＋预算下达通知文件头": "本项目技术委托要求书、立项审批页及预算下达通知原件首页；制度仅作依据。",
        "签字栏和预算通知文件头": "核对签字栏和预算通知原件首页图像。只有文本且无法核对时写明缺少原图，无法判断。不能宣称验证签名真实性。",
        "按不符合、无法判断、不适用、符合的顺序排列明细": (
            "按不符合、无法判断、不适用、符合的顺序排列明细，同状态内沿用原顺序，按展示顺序从1到8连续编号。"
            "每个检查项一行；同项有已确认不符合和待核实问题时，该行判不符合，证据列分别标明各问题及其状态。"
            "结论按每个独立问题本身的状态分组。"
        ),
    }
    # Match whole string constants. Preserve all other code, including deployed helpers.
    lines = source.splitlines(keepends=True)
    for prefix, replacement in changes.items():
        hits = [n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Constant)
                and isinstance(n.value, str) and n.value.startswith(prefix)]
        if len(hits) != 1 or hits[0].lineno != hits[0].end_lineno:
            raise ValueError("现网审查规则不同，请核对：" + prefix)
        n = hits[0]
        raw = lines[n.lineno-1].encode()
        lines[n.lineno-1] = (raw[:n.col_offset] + json.dumps(replacement, ensure_ascii=False).encode()
                              + raw[n.end_col_offset:]).decode()
    result = "".join(lines)
    compile(result, "rules.py", "exec")
    return result
