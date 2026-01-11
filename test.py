import google.generativeai as genai
genai.configure(api_key="AIzaSyCZWNEmIwm_D5m1lLiGbljCDaYNqDXIH40")

for m in genai.list_models():
    if "generateContent" in m.supported_generation_methods:
        print(m.name)
