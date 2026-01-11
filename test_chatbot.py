"""
Quick test script to verify chatbot is working.
Run this to test the /chat endpoint without the web interface.
"""
import requests
import json

BASE_URL = "http://localhost:5000"

def test_health():
    """Test health endpoint."""
    try:
        response = requests.get(f"{BASE_URL}/health", timeout=5)
        print("Health Check:")
        print(json.dumps(response.json(), indent=2))
        return response.status_code == 200
    except Exception as e:
        print(f"❌ Health check failed: {e}")
        return False

def test_chat(query):
    """Test chat endpoint with a query."""
    try:
        response = requests.post(
            f"{BASE_URL}/chat",
            json={"query": query},
            headers={"Content-Type": "application/json"},
            timeout=60
        )
        print(f"\nQuery: {query}")
        print(f"Status: {response.status_code}")
        data = response.json()
        print(f"Answer: {data.get('answer', 'No answer')}")
        print(f"Sources: {len(data.get('sources', []))} sources")
        if data.get('sources'):
            for src in data['sources']:
                print(f"  - {src.get('title', 'No title')}: {src.get('url', 'No URL')}")
        return response.status_code == 200
    except Exception as e:
        print(f"❌ Chat test failed: {e}")
        return False

if __name__ == "__main__":
    print("Testing Chatbot...")
    print("=" * 50)
    
    # Test health
    if not test_health():
        print("\n❌ Server is not responding. Make sure app.py is running!")
        exit(1)
    
    # Test simple queries
    test_queries = [
        "hi",
        "List the departments",
        "What is the address?"
    ]
    
    for query in test_queries:
        test_chat(query)
        print("-" * 50)

