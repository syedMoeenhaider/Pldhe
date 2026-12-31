"""PLDHE Breed Recognition - predict breed, mix composition and expected milk.
Usage: python predict.py photo.jpg [photo2.jpg ...]
Output: main breed first, then mix breeds with percentages, then expected milk.
Rules: confidence <55% or lead over 2nd <15% -> Not confirmed (no false pakka jawab).
Percentages are model estimates from the photo, not actual blood percentage.
"""
import sys, torch, torch.nn.functional as F
from torchvision import models, transforms
from PIL import Image

CLASSES = ["Friesian/HF type","Friesian cross","Jersey cross","Sahiwal zebu",
           "Cholistani zebu","Local zebu","Crossbred (mixed)"]
MILK = {"Friesian/HF type":"30-35","Friesian cross":"20-25","Jersey cross":"15-20 (fat zyada)",
        "Sahiwal zebu":"10-15","Cholistani zebu":"10-15","Local zebu":"5-10",
        "Crossbred (mixed)":"15-20"}

def load(path="breed_model.pt"):
    m = models.efficientnet_b0()
    m.classifier[1] = torch.nn.Linear(m.classifier[1].in_features, len(CLASSES))
    ck = torch.load(path, map_location="cpu")
    m.load_state_dict(ck["state"] if isinstance(ck, dict) and "state" in ck else ck)
    m.eval(); return m

TF = transforms.Compose([transforms.Resize((224,224)), transforms.ToTensor(),
    transforms.Normalize([0.485,0.456,0.406],[0.229,0.224,0.225])])

def predict(model, img_path):
    with torch.no_grad():
        probs = F.softmax(model(TF(Image.open(img_path).convert("RGB")).unsqueeze(0)), 1)[0]
    order = probs.argsort(descending=True).tolist()
    top = [(CLASSES[i], round(float(probs[i])*100)) for i in order[:3]]
    main, conf = top[0]; second = top[1][1]
    if conf < 55 or conf - second < 15:
        print(f"{img_path}: Breed: Not confirmed")
    else:
        print(f"{img_path}: Breed: {main} ({conf}%)")
    mix = ", ".join(f"{n} {p}%" for n,p in top[1:] if p >= 3)
    if mix: print(f"  Mix mein lagta hai: {mix} (andaza hai, asal blood % nahi)")
    print(f"  Expected milk: {MILK[main]} litre/day (estimate, guarantee nahi)")

if __name__ == "__main__":
    model = load(sys.argv[1] if len(sys.argv)>2 and sys.argv[1].endswith(".pt") else "breed_model.pt")
    for p in sys.argv[1:]:
        if not p.endswith(".pt"): predict(model, p)
