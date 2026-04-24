import cv2
import os

# 1. Setup directories
input_folder = 'data/'   # Put your RGB images here
output_folder = 'data/train' # Processed images go here
os.makedirs(output_folder, exist_ok=True)

# 2. Process all images
for filename in os.listdir(input_folder):
    if filename.endswith((".jpg", ".png", ".jpeg")):
        img_path = os.path.join(input_folder, filename)
        img = cv2.imread(img_path)

        # Convert to Grayscale (Simulates White Hot)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)

        # OPTIONAL: Invert for "Black Hot" (uncomment line below)
        # gray = cv2.bitwise_not(gray)

        # Save the file
        cv2.imwrite(os.path.join(output_folder, filename), gray)

print("Conversion Complete. Use 'datasets/thermal_sim' for training.")
