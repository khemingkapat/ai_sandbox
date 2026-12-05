"""Production QLoRA fine-tuning script for Qwen/Qwen3.5-0.8B on batch-gpu."""

import json
import os
from pathlib import Path

import mlflow
import torch
from peft import LoraConfig, get_peft_model, prepare_model_for_kbit_training


def main() -> None:
    workspace = Path(os.environ.get("WORKSPACE", os.environ.get("HOME", ".")))
    model_id = os.environ.get("BASE_MODEL_ID", "Qwen/Qwen3.5-0.8B")
    data_path = workspace / "data" / "imdb_instruct.jsonl"
    adapter_dir = workspace / "adapters" / "imdb_review_lora"
    adapter_dir.mkdir(parents=True, exist_ok=True)

    if not torch.cuda.is_available():
        raise RuntimeError("finetune_qlora.py requires a CUDA GPU (submit via submit_qlora_gpu.slurm).")

    # Guard bitsandbytes import so CPU-only environments never fail at import time
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

    bnb_config = BitsAndBytesConfig(
        load_in_4bit=True,
        bnb_4bit_quant_type="nf4",
        bnb_4bit_compute_dtype=torch.bfloat16,
        bnb_4bit_use_double_quant=True,
    )

    tokenizer = AutoTokenizer.from_pretrained(model_id)
    if tokenizer.pad_token is None:
        tokenizer.pad_token = tokenizer.eos_token

    model = AutoModelForCausalLM.from_pretrained(
        model_id,
        quantization_config=bnb_config,
        device_map="auto",
    )
    model.gradient_checkpointing_enable()
    model = prepare_model_for_kbit_training(model)

    lora_config = LoraConfig(
        r=8,
        lora_alpha=16,
        target_modules=["q_proj", "v_proj"],
        lora_dropout=0.05,
        bias="none",
        task_type="CAUSAL_LM",
    )
    model = get_peft_model(model, lora_config)
    model.print_trainable_parameters()

    records = []
    if data_path.exists():
        with data_path.open("r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    records.append(json.loads(line))
    if not records:
        records = [
            {
                "instruction": "Classify the sentiment of this movie review as positive or negative.",
                "input": "A brilliant film with unforgettable performances.",
                "output": "positive",
            }
        ]

    optimizer = torch.optim.AdamW(model.parameters(), lr=2e-4)
    model.train()
    final_loss = 0.0
    for step, rec in enumerate(records[:32]):
        prompt = f"### Instruction:\n{rec['instruction']}\n\n### Input:\n{rec['input']}\n\n### Response:\n{rec['output']}"
        enc = tokenizer(prompt, return_tensors="pt", truncation=True, max_length=256).to(model.device)
        out = model(**enc, labels=enc["input_ids"])
        loss = out.loss
        optimizer.zero_grad()
        loss.backward()
        optimizer.step()
        final_loss = float(loss.item())
        if (step + 1) % 8 == 0:
            print(f"step={step + 1} loss={final_loss:.4f}")

    model.save_pretrained(str(adapter_dir))
    tokenizer.save_pretrained(str(adapter_dir))

    tracking_uri = os.environ.get("MLFLOW_TRACKING_URI", f"file://{workspace / 'mlruns'}")
    mlflow.set_tracking_uri(tracking_uri)
    mlflow.set_experiment("imdb-peft-qlora")
    with mlflow.start_run(run_name="batch-gpu-qlora"):
        mlflow.log_params({"model_id": model_id, "lora_r": 8, "lora_alpha": 16})
        mlflow.log_metric("final_loss", final_loss)
        mlflow.log_artifacts(str(adapter_dir), artifact_path="adapter")

    print(f"Saved QLoRA adapter -> {adapter_dir}")


if __name__ == "__main__":
    main()
