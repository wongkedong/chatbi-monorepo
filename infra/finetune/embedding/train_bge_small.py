#!/usr/bin/env python3
"""轻量金融向量模型微调模板（BAAI/bge-small-zh-v1.5 + MultipleNegativesRankingLoss）。

输入为平台 ``GET /api/v1/rag/export-triplets`` 导出的对比学习三元组 JSONL，
逐行结构：
    {"query": "...", "positive": "...", "hard_negatives": ["...", "..."]}

支持 CPU 或单卡 GPU 微调，输出可直接填入平台 EMBEDDING_MODEL_NAME 的本地权重目录。

用法：
    python infra/finetune/embedding/train_bge_small.py \
        --train-file ./triplets.jsonl \
        --base-model BAAI/bge-small-zh-v1.5 \
        --output-dir ./models/bge-small-finance-v2 \
        --epochs 2 --batch-size 16 --learning-rate 2e-5

    # 强制 CPU
    python infra/finetune/embedding/train_bge_small.py \
        --train-file ./triplets.jsonl --output-dir ./models/bge-small-finance-v2 --device cpu
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from pathlib import Path
from typing import Any

DEFAULT_BASE_MODEL = "BAAI/bge-small-zh-v1.5"
DEFAULT_OUTPUT_DIR = "./models/bge-small-finance-v2"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="使用平台导出的三元组 JSONL 微调 BGE-small 轻量向量模型"
    )
    parser.add_argument(
        "--train-file",
        required=True,
        help="平台导出的三元组 JSONL 文件路径",
    )
    parser.add_argument(
        "--base-model",
        default=DEFAULT_BASE_MODEL,
        help=f"基座模型名称或本地权重目录（默认：{DEFAULT_BASE_MODEL}）",
    )
    parser.add_argument(
        "--output-dir",
        default=DEFAULT_OUTPUT_DIR,
        help=f"微调后权重保存目录（默认：{DEFAULT_OUTPUT_DIR}）",
    )
    parser.add_argument("--epochs", type=int, default=2, help="训练轮数（默认 2）")
    parser.add_argument("--batch-size", type=int, default=16, help="批次大小（默认 16）")
    parser.add_argument(
        "--learning-rate",
        type=float,
        default=2e-5,
        help="学习率（默认 2e-5）",
    )
    parser.add_argument(
        "--warmup-steps",
        type=int,
        default=20,
        help="学习率预热步数（默认 20）",
    )
    parser.add_argument(
        "--max-seq-length",
        type=int,
        default=256,
        help="最大序列长度（默认 256）",
    )
    parser.add_argument(
        "--max-hard-negatives",
        type=int,
        default=4,
        help="每条样本最多使用的难负样本数量（默认 4）",
    )
    parser.add_argument(
        "--device",
        default="",
        help="训练设备：cpu / cuda / 留空自动选择（有 GPU 用 cuda，否则 cpu）",
    )
    parser.add_argument("--seed", type=int, default=42, help="随机种子（默认 42）")
    return parser


def load_training_samples(
    train_file: Path,
    *,
    max_hard_negatives: int = 4,
) -> tuple[list[list[str]], int]:
    """读取三元组 JSONL，返回 (InputExample.texts 列表, 跳过行数)。"""
    if not train_file.is_file():
        raise FileNotFoundError(f"三元组文件不存在：{train_file}")
    samples: list[list[str]] = []
    skipped = 0
    with train_file.open("r", encoding="utf-8") as handle:
        for line_no, raw_line in enumerate(handle, start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                record: Any = json.loads(line)
            except json.JSONDecodeError:
                print(f"[WARN] 第 {line_no} 行不是合法 JSON，已跳过", file=sys.stderr)
                skipped += 1
                continue
            if not isinstance(record, dict):
                skipped += 1
                continue
            query = str(record.get("query") or "").strip()
            positive = str(record.get("positive") or "").strip()
            if not query or not positive:
                skipped += 1
                continue
            raw_negatives = record.get("hard_negatives") or []
            if isinstance(raw_negatives, str):
                raw_negatives = [raw_negatives]
            if not isinstance(raw_negatives, list):
                raw_negatives = []
            negatives: list[str] = []
            for item in raw_negatives:
                text = str(item or "").strip()
                if text and text != positive and text not in negatives:
                    negatives.append(text)
                if len(negatives) >= max(0, int(max_hard_negatives)):
                    break
            samples.append([query, positive, *negatives])
    return samples, skipped


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    train_file = Path(args.train_file).expanduser().resolve()
    output_dir = Path(args.output_dir).expanduser().resolve()

    try:
        samples, skipped = load_training_samples(
            train_file, max_hard_negatives=args.max_hard_negatives
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[ERROR] 读取训练数据失败：{exc}", file=sys.stderr)
        return 1
    if not samples:
        print("[ERROR] 未找到可用的训练三元组样本", file=sys.stderr)
        return 1

    # 延迟导入可选训练依赖，--help 与数据预检无需安装 PyTorch / sentence-transformers
    try:
        import torch
        from sentence_transformers import InputExample, SentenceTransformer, losses
        from torch.utils.data import DataLoader
    except Exception as exc:  # noqa: BLE001
        print(
            "[ERROR] 缺少训练依赖，请先安装：pip install torch sentence-transformers\n"
            f"详细错误：{exc}",
            file=sys.stderr,
        )
        return 2

    if args.epochs < 1:
        print("[ERROR] --epochs 必须 >= 1", file=sys.stderr)
        return 1
    if args.batch_size < 1:
        print("[ERROR] --batch-size 必须 >= 1", file=sys.stderr)
        return 1
    if args.learning_rate <= 0:
        print("[ERROR] --learning-rate 必须 > 0", file=sys.stderr)
        return 1

    random.seed(args.seed)
    torch.manual_seed(args.seed)
    device = str(args.device or "").strip().lower()
    if not device:
        device = "cuda" if torch.cuda.is_available() else "cpu"
    if device.startswith("cuda") and not torch.cuda.is_available():
        print("[WARN] 未检测到可用 CUDA，自动回退 CPU", file=sys.stderr)
        device = "cpu"
    if device.startswith("cuda"):
        torch.cuda.manual_seed_all(args.seed)

    print(f"[1/4] 加载基座模型：{args.base_model}（device={device}）")
    try:
        model = SentenceTransformer(args.base_model, device=device)
        model.max_seq_length = max(32, int(args.max_seq_length))
    except Exception as exc:  # noqa: BLE001
        print(f"[ERROR] 加载基座模型失败：{exc}", file=sys.stderr)
        return 1

    print(
        f"[2/4] 构建训练样本：可用 {len(samples)} 条，跳过 {skipped} 条，"
        f"batch_size={args.batch_size}, epochs={args.epochs}"
    )
    train_examples = [InputExample(texts=texts) for texts in samples]
    train_dataloader = DataLoader(
        train_examples,
        shuffle=True,
        batch_size=max(1, int(args.batch_size)),
        drop_last=False,
    )
    train_loss = losses.MultipleNegativesRankingLoss(model)

    print("[3/4] 开始训练 MultipleNegativesRankingLoss ...")
    try:
        model.fit(
            train_objectives=[(train_dataloader, train_loss)],
            epochs=int(args.epochs),
            warmup_steps=max(0, int(args.warmup_steps)),
            optimizer_params={"lr": float(args.learning_rate)},
            show_progress_bar=True,
            use_amp=device.startswith("cuda"),
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[ERROR] 模型微调失败：{exc}", file=sys.stderr)
        return 1

    print(f"[4/4] 保存微调权重目录：{output_dir}")
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        model.save(str(output_dir))
    except Exception as exc:  # noqa: BLE001
        print(f"[ERROR] 保存权重失败：{exc}", file=sys.stderr)
        return 1

    print("微调完成。请将 EMBEDDING_MODEL_NAME 指向该目录并构建新版索引。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
