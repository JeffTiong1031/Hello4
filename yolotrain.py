from ultralytics import YOLO

# 1. Load a pre-trained Nano model (lightest, best for drone CPUs)
model = YOLO('yolov8n.pt') 

# 2. Train the model on your custom thermal data
# 'data.yaml' points to your image/label paths
model.train(data='thermal_data.yaml', epochs=50, imgsz=640)

# 3. Run a test scan on a thermal video frame
results = model.predict(source='thermal_test_video.mp4', conf=0.5, show=True)
