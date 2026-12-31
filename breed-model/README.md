# PLDHE Breed Recognition Model

Punjab Livestock Digital Health Ecosystem (PLDHE) ka breed recognition model.
Photo do, model pehle main breed batata hai, phir mix mein kaun kaun si breeds
lagti hain percentages ke saath, aur expected milk (5-litre margin, estimate).

## Result
- **Test accuracy: 94.9%** (2,082 test photos, 12 epochs, EfficientNet-B0)
- Friesian/HF 186/191, Friesian cross 70/70, Jersey cross 140/142,
  Sahiwal 229/242, Cholistani 43/43, Local zebu 1094/1177, Crossbred 214/217
- Dataset: 10,506 photos (CID-21, Pakistan Cow Breed, Indian Cattle,
  Apna Punjab TV, Umar Khattab Dairy Farm - labelled by body points, not colour)

## Rules (doctor body-points method)
- Rang se breed nahi banti - hump, dewlap, kaan, frame, udder points dekh kar faisla
- Confidence 55% se kam ya dusri breed se 15% se kam farq -> "Not confirmed"
  (model jhoota pakka jawab nahi deta)
- Mix percentages model ke andaze hain, asal blood percentage nahi
  (asal blood % sirf pedigree record se pata chalta hai)
- Expected milk doctor points par, 5-litre margin, guarantee nahi
- Cows only - buffalo out of scope

## Setup
```
pip install -r requirements.txt
python predict.py photo.jpg
```
Model file `breed_model.pt` (16 MB) Google Drive par hai, download karke
isi folder mein rakho.

## Output example
```
photo.jpg: Breed: Crossbred (mixed) (70%)
  Mix mein lagta hai: Friesian cross 15%, Jersey cross 6%, Sahiwal zebu 3%
  Expected milk: 15-20 litre/day (estimate, guarantee nahi)
```
