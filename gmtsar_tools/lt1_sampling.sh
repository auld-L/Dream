#!/usr/bin/env bash
# 在 raw 目录：bash lt1_sampling.sh 20261128 20261214
# 默认只看参数。确认要处理时，在命令末尾加 --run，只处理副本。
set -eu
export LC_ALL=C
if [[ $# -lt 2 || $# -gt 3 || ( $# -eq 3 && $3 != --run ) ]]; then
    echo '用法：bash lt1_sampling.sh 主影像日期 从影像日期 [--run]'; exit 1
fi
master=$1
slave=$2
mode=${3:-preview}

# 1. 读取 PRM 中的参数。例如 PRF = 4000，取第 3 列的 4000。
#    同一个参数可以重复出现，但值必须一样。去掉小数末尾的零，方便比较。
read_prm() {
    awk -v key="$2" '
        $1 == key {
            if ($3 !~ /^[0-9]+([.][0-9]+)?$/ || $3 <= 0 || (found && value != $3)) bad=1
            value=$3; found=1
        }
        END {
            if (!found || bad) exit 1
            if (value ~ /[.]/) sub(/[.]?0+$/, "", value)
            print value
        }
    ' "$1.PRM" || { echo "请检查 $1.PRM 中的 $2" >&2; return 1; }
}

# 2. 分别读取两景的方位向采样率 PRF 和距离向采样率 fs。
prf1=$(read_prm "$master" PRF)
prf2=$(read_prm "$slave"  PRF)
fs1=$(read_prm "$master" rng_samp_rate)
fs2=$(read_prm "$slave"  rng_samp_rate)
echo "主影像 $master：PRF = $prf1 Hz，距离向 = $fs1 Hz"
echo "从影像 $slave：PRF = $prf2 Hz，距离向 = $fs2 Hz"

# 3. 如果两个方向都相同，到这里就结束。P7 就是这种情况。
if [[ $prf1 == "$prf2" && $fs1 == "$fs2" ]]; then
    echo '两景采样率完全一致，无需额外重采样。'
    exit 0
fi

# 4. 如果不同，分别从小到大排序，取最后一个（较大的值）。
new_prf=$(printf '%s\n' "$prf1" "$prf2" | sort -n | tail -1)
new_fs=$(printf '%s\n' "$fs1" "$fs2" | sort -n | tail -1)
echo "目标：PRF = $new_prf Hz，距离向 = $new_fs Hz"

# 5. 只处理没达到目标的影像。在副本上运行，避免 GMTSAR 覆盖原文件。
if [[ $mode == --run ]]; then
    mkdir sampled    # 如果已存在就停止，不覆盖上一次结果。
else
    echo '下面只是预览。微小差异通常不必额外处理。'
fi
for date in "$master" "$slave"; do
    prf=$(read_prm "$date" PRF)
    fs=$(read_prm "$date" rng_samp_rate)
    if [[ $prf == "$new_prf" && $fs == "$new_fs" ]]; then
        echo "$date 已是目标采样率，跳过。"
        continue
    fi
    echo "在副本上执行的命令：samp_slc.csh $date $new_prf $new_fs"
    if [[ $mode == --run ]]; then
        cp "$date.PRM" "$date.SLC" sampled/
        (cd sampled && samp_slc.csh "$date" "$new_prf" "$new_fs")
        # 检查输出文件大小。LT-1 复数短整型每个像素占 4 字节。
        rows=$(read_prm "sampled/$date" num_lines)
        cols=$(read_prm "sampled/$date" num_rng_bins)
        if [[ $(wc -c < "sampled/$date.SLC") -ne $((rows * cols * 4)) ]]; then
            echo '输出大小与 PRM 不符，请勿使用。'; exit 1
        fi
        echo "结果：sampled/$date.PRM 和 sampled/$date.SLC"
    fi
done
