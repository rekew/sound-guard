import asyncio, requests
from pypresence import AioClient
from pypresence.exceptions import DiscordError

CLIENT_ID = "1572231844470984835"
CLIENT_SECRET = "71jWFtegf4tUO1J2zQPeBYPw1FL0mXzP"
REDIRECT = "http://localhost"
SCOPES = ["rpc", "rpc.voice.write", "rpc.voice.read"]

async def main():
    rpc = AioClient(CLIENT_ID)
    await rpc.start()

    auth = await rpc.authorize(CLIENT_ID, SCOPES)
    r = requests.post("https://discord.com/api/oauth2/token", data={
        "grant_type": "authorization_code",
        "code": auth["data"]["code"],
        "redirect_uri": REDIRECT,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
    })
    token = r.json()["access_token"]

    me = await rpc.authenticate(token)
    my_id = me["data"]["user"]["id"]          # your own ID

    async def mute_user(uid, name=""):
        if uid == my_id:
            return                              # never touch yourself
        try:
            await rpc.set_user_voice_settings(uid, mute=True)
            print("muted", uid, name)
        except DiscordError as e:
            print("failed", uid, e)

    # mute everyone currently in your channel
    chan = await rpc.get_selected_voice_channel()
    for vs in chan["data"]["voice_states"]:
        await mute_user(vs["user"]["id"], vs["user"]["username"])

    # also mute people who join later
    async def on_join(payload):
        print(payload)                      # check the shape the first time
        user = payload["user"]
        await mute_user(user["id"], user["username"])

    await rpc.register_event(
        "VOICE_STATE_CREATE", on_join, args={"channel_id": chan["data"]["id"]}
    )

    await asyncio.Event().wait()                # keep running

asyncio.run(main())