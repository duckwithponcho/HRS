#NOTE: Put JWT verification logic here

import jwt

PUBLIC_KEY_PATH = "/app/keys/public.pem"


    
def verify_jwt(token: str):
    try:
        with open(PUBLIC_KEY_PATH, "r") as key_file:
            PUBLIC_KEY = key_file.read()
        payload = jwt.decode(token, PUBLIC_KEY, 
                             algorithms=["RS256"],
                             options={"require": ["exp","sub"]})
        return payload
    except (jwt.InvalidTokenError, OSError):
        return None
