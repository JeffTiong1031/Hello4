import cv2
import numpy as np
from ultralytics import YOLO

# 1. Load the model (ensure you use the correct .pt file)
model = YOLO('yolov8n-seg.pt') 

# Define IDs (0 is standard for human, change 15 to your Pikachu ID)
HUMAN_ID = 0
PIKACHU_ID = 15 

# 2. Open the Video
input_path = 'data/example3.mp4'
cap = cv2.VideoCapture(input_path)

# Get video properties
w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
fps = cap.get(cv2.CAP_PROP_FPS)
fourcc = cv2.VideoWriter_fourcc(*'mp4v')
out = cv2.VideoWriter('thermal_glow_output.mp4', fourcc, fps, (w, h))

while cap.isOpened():
    ret, frame = cap.read()
    if not ret:
        break

    # 3. Predict Masks
    results = model(frame, verbose=False)
    
    # Initialize separate masks for different glow levels
    mask_human = np.zeros((h, w), dtype=np.uint8)
    mask_pikachu = np.zeros((h, w), dtype=np.uint8)

    for result in results:
        if result.masks is not None:
            for i, mask in enumerate(result.masks.data):
                cls_id = int(result.boxes.cls[i])
                
                # Resize mask to match frame dimensions
                m = mask.cpu().numpy()
                m = cv2.resize(m, (w, h))
                binary_mask = (m > 0.5).astype(np.uint8) * 255
                
                if cls_id == HUMAN_ID:
                    mask_human = np.maximum(mask_human, binary_mask)
                elif cls_id == PIKACHU_ID:
                    mask_pikachu = np.maximum(mask_pikachu, binary_mask)

    # 4. Create the Background (Dimmed)
    final_frame = cv2.convertScaleAbs(frame, alpha=0.3, beta=0)

    # 5. Process Human (High Brightness/Glow)
    # alpha=2.0 (high contrast), beta=100 (bright glow)
    human_glow = cv2.convertScaleAbs(frame, alpha=2.0, beta=100)
    final_frame[mask_human > 0] = human_glow[mask_human > 0]

    # 6. Process Pikachu (Dimmer Glow)
    # alpha=1.2 (slight contrast), beta=30 (subtle glow)
    pika_glow = cv2.convertScaleAbs(frame, alpha=1.2, beta=30)
    final_frame[mask_pikachu > 0] = pika_glow[mask_pikachu > 0]

    # Save to output
    out.write(final_frame)

# Cleanup
cap.release()
out.release()
print("Video processing finished! Output saved as thermal_glow_output.mp4")
