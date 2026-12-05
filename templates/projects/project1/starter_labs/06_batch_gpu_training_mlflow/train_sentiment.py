#!/usr/bin/env python3
"""Module 06: Resumable PyTorch IMDb Sentiment Classifier with Central MLflow Tracking.

Runs cleanly on CPU (interactive pod) or CUDA (batch-gpu RTX 3060 Ti 8 GB VRAM)
with zero internet downloads. Supports atomic checkpointing and --resume.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

import mlflow
import torch
import torch.nn as nn
from torch.utils.data import DataLoader, Dataset


def resolve_paths() -> tuple[Path, str, Path]:
    workspace = Path(os.environ.get("WORKSPACE", os.environ.get("HOME", ".")))
    user = os.environ.get("USER", f"uid{os.getuid()}")
    storage_root = Path(os.environ.get("STORAGE_ROOT", "/mnt/storage"))
    return workspace, user, storage_root


def clean_text(text: str) -> str:
    text = re.sub(r"<br\s*/?>", " ", text, flags=re.IGNORECASE)
    return re.sub(r"\s+", " ", text).strip()


def load_imdb_records(data_path: Path, max_samples: int | None = None) -> list[dict]:
    """Load preprocessed Parquet (Module 05) or fall back to raw IMDb CSV."""
    records: list[dict] = []
    if data_path.suffix == ".parquet" and data_path.exists():
        import pyarrow.parquet as pq

        table = pq.read_table(data_path)
        cols = table.to_pydict()
        n = len(cols["review_clean"])
        for i in range(n):
            records.append(
                {
                    "review_id": int(cols["review_id"][i]),
                    "review_clean": str(cols["review_clean"][i]),
                    "label": int(cols["label"][i]),
                    "split": str(cols["split"][i]),
                }
            )
    else:
        if not data_path.exists():
            raise FileNotFoundError(f"Dataset not found: {data_path}")
        with data_path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            rows = list(reader)
        n_total = len(rows)
        val_count = max(1, n_total // 5) if n_total >= 2 else 0
        for idx, row in enumerate(rows):
            sentiment = row["sentiment"].strip().lower()
            split = "val" if idx >= (n_total - val_count) else "train"
            records.append(
                {
                    "review_id": idx,
                    "review_clean": clean_text(row["review"]),
                    "label": 1 if sentiment == "positive" else 0,
                    "split": split,
                }
            )

    if max_samples is not None and max_samples > 0:
        records = records[:max_samples]
    return records


def hash_encode(text: str, vocab_size: int = 2048, seq_len: int = 64) -> list[int]:
    tokens = text.lower().split()[:seq_len]
    ids = [
        (int(hashlib.md5(tok.encode("utf-8")).hexdigest(), 16) % (vocab_size - 1)) + 1
        for tok in tokens
    ]
    if len(ids) < seq_len:
        ids.extend([0] * (seq_len - len(ids)))
    return ids


class HashedReviewDataset(Dataset):
    def __init__(self, records: list[dict], vocab_size: int = 2048, seq_len: int = 64):
        self.x = torch.tensor(
            [hash_encode(r["review_clean"], vocab_size, seq_len) for r in records],
            dtype=torch.long,
        )
        self.y = torch.tensor([r["label"] for r in records], dtype=torch.float32)

    def __len__(self) -> int:
        return len(self.y)

    def __getitem__(self, idx: int) -> tuple[torch.Tensor, torch.Tensor]:
        return self.x[idx], self.y[idx]


class CompactSentimentNet(nn.Module):
    def __init__(self, vocab_size: int = 2048, embed_dim: int = 32):
        super().__init__()
        self.embedding = nn.Embedding(vocab_size, embed_dim, padding_idx=0)
        self.classifier = nn.Sequential(
            nn.Linear(embed_dim, 32),
            nn.ReLU(),
            nn.Dropout(0.1),
            nn.Linear(32, 1),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        emb = self.embedding(x).mean(dim=1)
        return self.classifier(emb).squeeze(-1)


def atomic_torch_save(state: dict, target_path: Path) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(".pt.tmp")
    torch.save(state, tmp_path)
    os.replace(tmp_path, target_path)


def resolve_mlflow_uri(workspace: Path) -> str:
    uri = os.environ.get("MLFLOW_TRACKING_URI", "").strip()
    if uri.startswith(("http://", "https://")):
        try:
            urllib.request.urlopen(uri.rstrip("/") + "/health", timeout=2.0)
            return uri
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            print(f"[mlflow] Remote URI '{uri}' unreachable ({exc}); falling back to local file store.")
    db_path = (workspace / "mlflow.db").resolve()
    return f"sqlite:///{db_path}"


def evaluate(model: nn.Module, loader: DataLoader, criterion: nn.Module, device: torch.device) -> tuple[float, float]:
    model.eval()
    total_loss = 0.0
    correct = 0
    total = 0
    with torch.no_grad():
        for xb, yb in loader:
            xb, yb = xb.to(device), yb.to(device)
            logits = model(xb)
            loss = criterion(logits, yb)
            total_loss += float(loss.item()) * len(yb)
            preds = (torch.sigmoid(logits) >= 0.5).float()
            correct += int((preds == yb).sum().item())
            total += len(yb)
    return total_loss / max(1, total), correct / max(1, total)


def main() -> None:
    workspace, user, storage_root = resolve_paths()
    default_parquet = workspace / "data" / "imdb_clean.parquet"
    default_csv = storage_root / "datasets" / "nlp" / "imdb" / "train.csv"
    default_data = default_parquet if default_parquet.exists() else default_csv

    parser = argparse.ArgumentParser(description="Train resumable IMDb sentiment classifier.")
    parser.add_argument("--data", type=Path, default=default_data)
    parser.add_argument("--checkpoint-dir", type=Path, default=workspace / "checkpoints")
    parser.add_argument("--epochs", type=int, default=4)
    parser.add_argument("--batch-size", type=int, default=16)
    parser.add_argument("--lr", type=float, default=1e-2)
    parser.add_argument("--vocab-size", type=int, default=2048)
    parser.add_argument("--max-samples", type=int, default=0)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--mlflow-experiment", type=str, default=f"imdb_m06_sentiment_{user}")
    args = parser.parse_args()

    torch.manual_seed(args.seed)
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"[device] Using {device}")

    records = load_imdb_records(args.data, max_samples=args.max_samples or None)
    train_recs = [r for r in records if r["split"] == "train"] or records
    val_recs = [r for r in records if r["split"] == "val"] or records[-1:]

    train_ds = HashedReviewDataset(train_recs, vocab_size=args.vocab_size)
    val_ds = HashedReviewDataset(val_recs, vocab_size=args.vocab_size)
    train_loader = DataLoader(train_ds, batch_size=min(args.batch_size, len(train_ds)), shuffle=True, drop_last=False)
    val_loader = DataLoader(val_ds, batch_size=min(args.batch_size, len(val_ds)), shuffle=False, drop_last=False)

    model = CompactSentimentNet(vocab_size=args.vocab_size).to(device)
    optimizer = torch.optim.Adam(model.parameters(), lr=args.lr)
    criterion = nn.BCEWithLogitsLoss()

    latest_ckpt = args.checkpoint_dir / "imdb_sentiment_latest.pt"
    best_ckpt = args.checkpoint_dir / "imdb_sentiment_best.pt"
    start_epoch = 1
    best_val_loss = float("inf")

    if args.resume and latest_ckpt.exists():
        ckpt = torch.load(latest_ckpt, map_location=device, weights_only=True)
        model.load_state_dict(ckpt["model_state_dict"])
        optimizer.load_state_dict(ckpt["optimizer_state_dict"])
        start_epoch = int(ckpt["epoch"]) + 1
        best_val_loss = float(ckpt.get("best_val_loss", float("inf")))
        print(f"[resume] Loaded checkpoint from epoch {ckpt['epoch']}; resuming at epoch {start_epoch}.")

    tracking_uri = resolve_mlflow_uri(workspace)
    mlflow.set_tracking_uri(tracking_uri)
    mlflow.set_experiment(args.mlflow_experiment)

    with mlflow.start_run(run_name=f"m06_{'resume' if args.resume else 'fresh'}_e{args.epochs}"):
        mlflow.log_params(
            {
                "device": str(device),
                "epochs": args.epochs,
                "start_epoch": start_epoch,
                "train_samples": len(train_ds),
                "val_samples": len(val_ds),
                "vocab_size": args.vocab_size,
                "resumed": args.resume and start_epoch > 1,
            }
        )

        for epoch in range(start_epoch, args.epochs + 1):
            model.train()
            running_loss = 0.0
            for xb, yb in train_loader:
                xb, yb = xb.to(device), yb.to(device)
                optimizer.zero_grad()
                loss = criterion(model(xb), yb)
                loss.backward()
                optimizer.step()
                running_loss += float(loss.item()) * len(yb)

            train_loss = running_loss / max(1, len(train_ds))
            val_loss, val_acc = evaluate(model, val_loader, criterion, device)
            print(f"Epoch {epoch}/{args.epochs} | train_loss={train_loss:.4f} | val_loss={val_loss:.4f} | val_acc={val_acc:.4f}")

            mlflow.log_metrics({"train_loss": train_loss, "val_loss": val_loss, "val_acc": val_acc}, step=epoch)

            if val_loss <= best_val_loss:
                best_val_loss = val_loss
            state = {
                "epoch": epoch,
                "model_state_dict": model.state_dict(),
                "optimizer_state_dict": optimizer.state_dict(),
                "val_loss": val_loss,
                "val_acc": val_acc,
                "best_val_loss": best_val_loss,
                "vocab_size": args.vocab_size,
            }
            atomic_torch_save(state, latest_ckpt)
            if val_loss <= best_val_loss:
                atomic_torch_save(state, best_ckpt)

        if best_ckpt.exists():
            mlflow.log_artifact(str(best_ckpt), artifact_path="checkpoints")

    print(f"[done] Latest checkpoint: {latest_ckpt} | Best checkpoint: {best_ckpt}")


if __name__ == "__main__":
    main()
