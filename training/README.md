# Detector training (Kaggle)

The two notebooks that trained the RADS detector. Both train **YOLO26s** (COCO-pretrained, ultralytics 8.4.216) on
Kaggle with a **Tesla T4** GPU, with the same data and settings; only the image size differs.

| Notebook | Image size | Result (held-out test set) |
|---|---|---|
| `RADS_YOLO26s_v1_640.ipynb` | 640 px | precision 0.762, recall 0.686, mAP@0.5 0.703 |
| `RADS_YOLO26s_v2_960.ipynb` | 960 px | precision 0.816, recall 0.736, mAP@0.5 0.757 – **chosen model** |

The chosen model, v2 at 960 px, is the file `v2_960_best.pt` that the pipeline worker loads (`models/`, not in git;
see the main README).

## Dataset

15 classes: `person`, `head_covered`, `head_uncovered`, `mask_on`, `mask_off`, `apron`, `no_apron`, `hand_bare`,
`hand_gloved`, `rte_food`, `raw_meat`, `smoking`, `phone`, `bin_closed`, `bin_open`.
2,647 training images (with augmentation) and 280 validation images. The dataset is a private Kaggle dataset and is
not public, to protect the people filmed; the preparation scripts and records are in `data_prep/`.

## Settings

Up to 150 epochs, patience 50, batch 16, seed 0, scale 0.3, horizontal flip 0.5, mosaic closed for the last 10
epochs. Each notebook first checks the dataset (class names, image and box counts) and stops if anything differs.
Set `QUICK_TEST = True` for a one-epoch check, then `False` and *Save Version → Save & Run All*. The output is a zip
with `best.pt`, the training curves, validation metrics and `training_summary.json`.

## Results

The held-out test-set results of both models, and the choice of v2 960, are in the project report, Section 4.3.
