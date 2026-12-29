#!/bin/sh
# 验收的验收：故意弄坏核心逻辑，确认验收真的会红。
#
# 为什么需要：10 步验收如果坏掉任何一环都照样 PASS，那它就只是仪式。
# 本脚本对三个层次各打一枪：
#   A 对账差异判定失效（端到端流程须拒绝切换）  -> verify_flow
#   B 单号分配退化为"读末号 +1"（并发须抓到重号） -> run_concurrency_pg 的单号用例
#   C 写视图事务被去掉（单元测试须抓到半截写入） -> test_write_atomicity
#
# 每个用例都做两段断言：
#   1) 变异后对应验收步骤必须**非零退出**（假绿=失败）
#   2) 恢复原文件后再跑一次，必须**零退出**（防止"恢复失败"被误读成"咬不住"）
#
# 只跑相关步骤而非整套 acceptance：单次可跑完，且定位更准。
# 结论行：BITES=ALL BITE / BITES=WEAK

set -u
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT" || exit 1
PY=${PY:-}
if [ -z "$PY" ]; then
  if [ -x "$ROOT/.venv/bin/python" ]; then PY="$ROOT/.venv/bin/python"; else PY=python3; fi
fi
FAIL=0

work() { # $1=描述 $2=文件 $3=变异代码(python, 读 argv[1] 原文件路径) $4=验收命令
    desc="$1"; file="$2"; mutate="$3"; verify="$4"
    bak="/tmp/bites.$(basename "$file").bak"
    cp "$file" "$bak" || { echo "[FAIL] 备份 $file 失败"; FAIL=1; return; }

    "$PY" - "$file" "$mutate" <<'PY' || { echo "[FAIL] 变异未落地：$desc"; cp "$bak" "$file"; FAIL=1; return; }
import sys, pathlib
path, snippet = sys.argv[1], sys.argv[2]
p = pathlib.Path(path)
orig = p.read_text(encoding="utf-8")
new = eval(snippet)  # noqa: S307 - 本脚本内的固定片段
if new == orig:
    raise SystemExit("变异后文本未变化，锚点过期")
p.write_text(new, encoding="utf-8", newline="\n")
PY

    echo "--- 变异：$desc"
    if sh -c "$verify" >/tmp/bites.log 2>&1; then
        echo "  [WEAK] 变异后验收仍通过 -> 这一步是假绿"
        FAIL=1
    else
        echo "  [BITE] 变异被验收抓到"
        # 证据：把第一条失败/异常行贴出来，避免"抓住"其实是环境故障
        { grep -m1 -E "\[FAIL\]" /tmp/bites.log \
            || grep -m1 -E "FAILED \(|AssertionError|Error:" /tmp/bites.log; } \
            | cut -c1-110 | sed 's/^/       ← /'
    fi

    cp "$bak" "$file"
    if sh -c "$verify" >/tmp/bites_restore.log 2>&1; then
        echo "  [OK] 恢复后验收通过"
    else
        echo "  [FAIL] 恢复后验收不通过（可能是恢复失败，或环境已脏）"
        FAIL=1
    fi
}

# A: 层1 差异不再产出 -> 端到端应拒绝给绿灯
work "层1 对账差异失效" inventory/services/projection.py \
    "orig.replace('            if legacy_qty != ledger_qty:', '            if False and legacy_qty != ledger_qty:', 1)" \
    "bash scripts/verify_flow.sh"

# B: 编号退回"读末号 +1" -> 并发必须抓到重号
work "单号分配退化" core/services/doc_number.py \
    "orig.replace('    prefix = _DOC_TYPES[doc_type][0]', '    prefix = _DOC_TYPES[doc_type][0]\n    _d = timezone.now().strftime(\"%Y%m%d\")\n    return f\"{prefix}{_d}{_max_existing(tenant_id, doc_type, prefix, _d) + 1}\"', 1)" \
    "bash scripts/run_concurrency_pg.sh core.tests.test_doc_number_concurrency"

# C: 建明细失去事务 -> 单测必须抓到"半截状态"
work "ASN 建明细去事务" asn/views.py \
    "orig.replace('''    @transaction.atomic
    def create(self, request, *args, **kwargs):
        data = self.request.data
        if AsnListModel.objects.filter(openid=self.request.auth.openid, asn_code=str(data['asn_code']), is_delete=False).exists():
            # 明细只在草稿(1)可加''', '''    def create(self, request, *args, **kwargs):
        data = self.request.data
        if AsnListModel.objects.filter(openid=self.request.auth.openid, asn_code=str(data['asn_code']), is_delete=False).exists():
            # 明细只在草稿(1)可加''', 1)" \
    "$PY manage.py test core.tests.test_write_atomicity -v 0"

echo ""
[ "$FAIL" -eq 0 ] && echo "BITES=ALL BITE" || echo "BITES=WEAK"
exit "$FAIL"
