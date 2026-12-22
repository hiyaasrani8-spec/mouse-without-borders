# Mouse Without Borders (Windows ↔ macOS)

Microsoft PowerToys **Mouse Without Borders**–এর আদলে তৈরি লো-ল্যাটেন্সি (UDP মাউস মুভমেন্ট + এনক্রিপ্টেড TCP কন্ট্রোল) ক্রস-প্ল্যাটফর্ম অ্যাপ।

## Features
- **Zero-lag UDP Mouse Stream:** মাউস স্ক্রিনের এজ পার হলে সাথে সাথে অন্য মেশিনে চলে যায়; **Remote Mouse Speed** স্লাইডার (`0.5x – 4.0x`) দিয়ে Retina Mac-এর স্পিড কন্ট্রোল করা যায়।
- **PowerToys-style Layout & Security Key:** একই Security Key দিয়ে একই Wi-Fi/LAN-এ অটো-ডিসকভার অথবা সরাসরি IP দিয়ে কানেক্ট।
- **Smart Keyboard Mapping:** `Swap Ctrl ↔ Cmd` অন থাকলে Windows-এর `Ctrl+C / Ctrl+V` Mac-এ `Cmd+C / Cmd+V` হিসেবে কাজ করে।
- **Clipboard Sync & File Transfer:** টেক্সট কপি-পেস্ট অটো-সিঙ্ক এবং `Send File` দিয়ে যেকোনো ফাইল পাঠানো যায় (`~/Downloads/MouseWithoutBorders`-এ সেভ হয়)।
- **Emergency Release Hotkey:** যেকোনো সময় `Ctrl + Alt + Home` চাপলে সাথে সাথে লোকাল পিসিতে নিয়ন্ত্রণ ফিরে আসবে।

## 1. Windows-এ চালানোর নিয়ম (Single App)
একটা সিঙ্গেল অ্যাপ হিসেবেই বিল্ড করা আছে—সরাসরি ডাবল ক্লিক করুন:
- **`MouseWithoutBorders.exe`** (আলাদা করে Python চালানো বা কোনো কিছু ইনস্টল করতে হবে না)

## 2. Mac-এ চালানোর সবচেয়ে সহজ নিয়ম (কোনো ইনস্টল লাগবে না!)
`mouse-without-borders` ফোল্ডারটি Mac-এ কপি করুন, তারপর Mac-এর Terminal খুলে ফোল্ডারে ঢুকে লিখুন:
```bash
python3 main.py
```
- **কোনো `pip install`, `brew` বা `setup` কিচ্ছু লাগবে না!** সরাসরি আপনার Mac-এর ব্রাউজারে কন্ট্রোল প্যানেল খুলে যাবে (অথবা `tkinter` থাকলে ডেস্কটপ অ্যাপ খুলবে)।
- **macOS Permission (অবশ্যই দিতে হবে):**
  `System Settings > Privacy & Security > Accessibility` এবং `Input Monitoring`-এ গিয়ে **Terminal** অন করে দিন।

## 3. কানেক্ট করার ধাপ
1. দুটো মেশিনেই অ্যাপটি চালু করুন।
2. **Windows**-এর **Security Key** কপি করে **Mac**-এর **Security Key** বক্সে পেস্ট করে **Apply Key** চাপুন।
3. একই Wi-Fi/LAN-এ থাকলে কিছুক্ষণের মধ্যেই দুটো মেশিন অটো কানেক্ট হবে (না হলে এক মেশিনের IP অন্য মেশিনে বসিয়ে **Connect** চাপুন)।
4. **Device Layout**-এ `◀` / `▶` দিয়ে বামে Windows এবং ডানে Mac সাজিয়ে নিন।
