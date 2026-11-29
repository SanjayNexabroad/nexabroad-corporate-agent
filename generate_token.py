import os
import json
from google_auth_oauthlib.flow import InstalledAppFlow

SCOPES = ['https://www.googleapis.com/auth/calendar']

def generate_token():
    if not os.path.exists('credentials.json'):
        print("Error: credentials.json not found! Download it from Google Cloud Console first.")
        return

    flow = InstalledAppFlow.from_client_secrets_file('credentials.json', SCOPES)
    creds = flow.run_local_server(port=0)
    
    token_data = creds.to_json()
    with open('token.json', 'w') as f:
        f.write(token_data)
        
    print("\nSUCCESS! token.json generated.")
    print("For Render, copy the JSON inside token.json (or base64 encode it) into GOOGLE_CREDENTIALS_JSON:")
    print("-" * 50)
    print(token_data)
    print("-" * 50)

if __name__ == '__main__':
    generate_token()
