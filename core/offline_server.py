import asyncio
import aiohttp
import secrets
import json
from uuid import UUID, uuid4
from typing import Awaitable, Callable

from hashlib import sha1
from cryptography.hazmat.decrepit.ciphers.modes import CFB8
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, CipherContext

private_key = rsa.generate_private_key(public_exponent=65537, key_size=1024)
public_der = private_key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)


# https://minecraft.wiki/w/Java_Edition_protocol/Packets#VarInt_and_VarLong
async def read_varint(reader: asyncio.StreamReader):
    value = 0
    for shift in range(0, 35, 7):
        byte = (await reader.readexactly(1))[0]
        value |= (byte & 0x7f) << shift
        if byte < 0x80:
            return value
    raise ValueError("Invalid VarInt")
async def read_varint_encrypted(reader: asyncio.StreamReader, decryptor: CipherContext):
    value = 0
    for shift in range(0, 35, 7):
        byte = decryptor.update((await reader.readexactly(1)))[0]
        value |= (byte & 0x7f) << shift
        if byte < 0x80:
            return value
    raise ValueError("Invalid VarInt")
def varint(n):
    data = bytearray()
    while n >= 128:
        data.append((n & 127) | 128)
        n >>= 7
    data.append(n)
    return bytes(data)
def byte_array(data): return varint(len(data)) + data
def nbt_string(text: str):
    data = text.encode("ascii")
    return len(data).to_bytes(2, "big") + data
def nbt_int(value: int) -> bytes:
    return bytes(((value >> 24) & 0xFF, (value >> 16) & 0xFF, (value >> 8) & 0xFF, value & 0xFF))

async def request_encryption(writer: asyncio.StreamWriter, microslop):
    # https://minecraft.wiki/w/Java_Edition_protocol/Packets#Encryption_Request
    token = secrets.token_bytes(4)
    body = b"\x01\x00" + byte_array(public_der) + byte_array(token)
    if microslop: body += bytes([microslop])
    writer.write(byte_array(body))
    await writer.drain()
    return token
async def read_encryption_response(reader, token):
    # https://minecraft.wiki/w/Java_Edition_protocol/Packets#Encryption_Response
    packet = await asyncio.wait_for(read_packet(reader), timeout=10)
    size = private_key.key_size // 8
    prefix = varint(size)
    first = 1+len(prefix)
    second = first+size + len(prefix)
    if (len(packet) != second+size or packet[:first] != b"\x01"+prefix or packet[first+size:second] != prefix):
        raise ValueError("Invalid encryption response")
    secret = private_key.decrypt(packet[first:first+size], padding.PKCS1v15())
    echoed = private_key.decrypt(packet[second:], padding.PKCS1v15())
    if len(secret) != 16 or not secrets.compare_digest(echoed, token):
        raise ValueError("Invalid encryption response")
    return secret
async def verify_microslop(secret: bytes, username: str, server_id="") -> UUID | None:
    # https://minecraft.wiki/w/Java_Edition_protocol/Encryption#Server
    # https://github.com/ammaraskar/pyCraft/blob/master/minecraft/networking/encryption.py
    verification_hash = sha1()
    verification_hash.update(server_id.encode('utf-8'))
    verification_hash.update(secret)
    verification_hash.update(public_der)
    verification_hash = format(int.from_bytes(verification_hash.digest(), byteorder='big', signed=True), 'x')
    async with aiohttp.request("GET", "https://sessionserver.mojang.com/session/minecraft/hasJoined", timeout=aiohttp.ClientTimeout(total=5),
                               params={"username": username, "serverId": verification_hash}) as response:
        if response.status != 200:
            return None
        profile = await response.json()
        return UUID(profile["id"])

async def read_packet(reader: asyncio.StreamReader):
    size = await read_varint(reader)
    if not 1 <= size <= 4096:
        raise ValueError("Unexpected packet size")
    return await reader.readexactly(size)
async def read_packet_encrypted(reader: asyncio.StreamReader, decryptor: CipherContext):
    size = await read_varint_encrypted(reader, decryptor)
    if not 1 <= size <= 4096:
        raise ValueError("Unexpected packet size")
    return decryptor.update(await reader.readexactly(size))


class OfflineServer:
    def __init__(self, *, name: str, description: str, max_players: int, version: str, protocol: int, whitelist_path: str, microslop: bool, server_wakeup: Callable[[], Awaitable[None]],
                 transfer_host: str|None = None, transfer_port: int|None = None, on_finish: Callable[[], Awaitable[None]]):
        """
            Transfers are supported since 1.20.5\n
            Include transfer_host transfer_port and transport_ready together for it to work.
        """
        self.name            = name
        self.description     = description
        self.max_players     = max_players
        self.version         = version
        self.protocol        = protocol
        self.microslop       = microslop
        self.server_wakeup   = server_wakeup
        self.transfer_host   = transfer_host
        self.transfer_port   = transfer_port
        try:
            with open(whitelist_path, encoding="utf-8") as file:
                self.whitelist = {UUID(row["uuid"]) for row in json.load(file)}
        except (OSError, ValueError, KeyError, TypeError):
            self.whitelist = None
        self.session_uuid = uuid4()
        self.server = None
        self.transport_ready, self.transport_crash = False, False
        self.on_finish = on_finish

    def loading_dialog(self):
        # https://minecraft.1wiki/w/Dialog#Dialog_format
        return (0x13 if self.protocol > 776 else 0x12), (b"\x0a"
        + b"\x08" + nbt_string("type") + nbt_string("minecraft:notice")
        + b"\x0a" + nbt_string("title")
        + b"\x08" + nbt_string("text") + nbt_string(f"====== Booting {self.name}... Please hold ======")
        + b"\x08" + nbt_string("color") + nbt_string(f"#beffaf") + b"\x00"
        + b"\x0a" + nbt_string("body")
            + b"\x03" + nbt_string("width") + nbt_int(250)
            + b"\x08" + nbt_string("type") + nbt_string("minecraft:plain_message")
            + b"\x0a" + nbt_string("contents")
            + b"\x08" + nbt_string("text") + nbt_string(
                "Starting server instance...\n"
                "Please hold!\n"
                "You will be transferred automatically.\n\n\n")
            + b"\x09" + nbt_string("extra") + b"\x0a\x00\x00\x00\x03"
                + b"\x08" + nbt_string("font") + nbt_string("minecraft:uniform")
                + b"\x08" + nbt_string("color") + nbt_string(f"#beffaf")
                + b"\x01" + nbt_string("bold") + b"\x01"
                + b"\x08" + nbt_string("text") + nbt_string(
                    "   / _  / __  ___ ____ /   _        _ \n"
                    "  / // / /_ /      /  /_/ // /   / // \n"
                    " / // / /_ /     /   /\\  // / / / //  \n"
                    "/___ /___  \\__ /___ /  \\    \\/\\/      "
                ) + b"\x00"
                + b"\x08" + nbt_string("text") + nbt_string("\n\n LoleczMCHositng - ") + b"\x00"
                + b"\x08" + nbt_string("text") + nbt_string("minecraft.loleczkowo.com")
                + b"\x08" + nbt_string("color") + nbt_string("#55aaff")
                + b"\x01" + nbt_string("underlined") + b"\x01"
                + b"\x0a" + nbt_string("click_event")
                    + b"\x08" + nbt_string("action") + nbt_string("open_url")
                    + b"\x08" + nbt_string("url") + nbt_string("https://minecraft.loleczkowo.com") + b"\x00"
                b"\x00\x00"
            b"\x00"
        + b"\x0a" + nbt_string("action")
            + b"\x08" + nbt_string("label") + nbt_string("Exit")
            + b"\x00"
        b"\x00"
        )

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        # print("Connected:", writer.get_extra_info("peername"))
        async def send(packet_id, payload):
            body = varint(packet_id) + payload
            writer.write(byte_array(body))
            await writer.drain()
        async def read(): return await read_packet(reader)
        try:
            handshake = await read()
            intent = handshake[-1]

            if intent == 1:
                # https://minecraft.wiki/w/Java_Edition_protocol/Packets#Status_Response
                # https://minecraft.wiki/w/Java_Edition_protocol/Server_List_Ping#Status_Response
                request = await read()
                if request != b"\x00": return
                await send(0x00, byte_array(json.dumps({
                        "version": {"name": self.version, "protocol": self.protocol},
                        "players": {"max":self.max_players, "online":0},
                        "description": {"text": "§c(OFF) §r"+self.description},
                    }, ensure_ascii=False
                ).encode("utf-8")))
                # https://minecraft.wiki/w/Java_Edition_protocol/Server_List_Ping#Ping_Request
                ping = await read()
                if len(ping) != 9 or ping[0] != 0x01: return
                writer.write(b"\x09"+ping)
                await writer.drain()

            elif intent == 2:
                # https://minecraft.wiki/w/Java_Edition_protocol/Packets#Login_Start
                login_start = await read()
                if len(login_start) < 16+2+1 or login_start[0] != 0: return
                nickname_lenght = login_start[1]
                if nickname_lenght < 0 or nickname_lenght > 16: return
                nickname_end = nickname_lenght+2
                if len(login_start) != nickname_end+16: return
                nickname = login_start[2:nickname_end].decode("ascii")
                uuid = UUID(bytes=login_start[nickname_end:])

                permitted = True
                if self.microslop or self.protocol > 766:
                    token = await request_encryption(writer, self.microslop if self.protocol > 766 else None)
                    secret = await read_encryption_response(reader, token)
                    encryptor = Cipher(algorithms.AES(secret), CFB8(secret)).encryptor()
                    decryptor = Cipher(algorithms.AES(secret), CFB8(secret)).decryptor()
                    async def send(packet_id, payload):
                        body = varint(packet_id) + payload
                        writer.write(encryptor.update(byte_array(body)))
                        await writer.drain()
                    async def read(): return await read_packet_encrypted(reader, decryptor)
                    if self.microslop:
                        real_uuid = await verify_microslop(secret, nickname)
                        if uuid != real_uuid: permitted=False
                        uuid = real_uuid
                if self.whitelist:
                    if uuid not in self.whitelist:
                        permitted=False
                if permitted:
                    await self.server_wakeup()
                    if self.transfer_host and self.transfer_port:
                        # https://minecraft.wiki/w/Java_Edition_protocol/Packets#Login_Success
                        body = uuid.bytes + byte_array(nickname.encode("utf-8")) + varint(0)
                        if self.protocol in (766, 767):
                            body += b"\x01"
                        if self.protocol >= 776:
                            body += self.session_uuid.bytes
                        await send(0x02, body)
                        if await read() != b"\x03": return  # https://minecraft.wiki/w/Java_Edition_protocol/Packets#Login_Acknowledged
                        if self.protocol >= 771:
                            # https://minecraft.wiki/w/Java_Edition_protocol/Packets#Show_Dialog_(configuration)
                            await send(*self.loading_dialog())
                        # https://minecraft.wiki/w/Java_Edition_protocol/Packets#Keep_Alive_(serverbound)
                        async def wait_for_pong(nonce, read: Callable[[], Awaitable[bytes]]):
                            while True:
                                packet = await read()
                                if packet[0] == 0x04:
                                    return packet[1:] == nonce
                        while not self.transport_ready:
                            if self.transport_crash: 
                                await send(0x18, b"")  # https://minecraft.wiki/w/Java_Edition_protocol/Packets#Clear_Dialog
                                # https://minecraft.wiki/w/Java_Edition_protocol/Packets#Disconnect_(login)
                                await send(0x00, byte_array(json.dumps({
                                    "text": f"{self.name} Crashed!", "color": "#ff9999", "bold": True,
                                }).encode("utf-8")))
                                await self.on_finish()
                            # https://minecraft.wiki/w/Java_Edition_protocol/Packets#Keep_Alive_(clientbound)
                            nonce = secrets.token_bytes(8)
                            await send(0x04, nonce)
                            if not await asyncio.wait_for(wait_for_pong(nonce, read), 30):
                                return
                            await asyncio.sleep(10)
                        # https://minecraft.wiki/w/Java_Edition_protocol/Packets#Transfer
                        payload = byte_array(self.transfer_host.encode("utf-8")) + varint(self.transfer_port)
                        if self.protocol >= 778:
                            payload += varint(0)
                        await send(0x0c if self.protocol >= 777 else 0x0b, payload)
                        self.ready_to_close = True
                    else:
                        # https://minecraft.wiki/w/Java_Edition_protocol/Packets#Disconnect_(login)
                        await send(0x00, byte_array(json.dumps({
                            "text": f"Booting {self.name}...\nRecconect shortly!",
                            "color": "#beffaf",
                            "bold": True,
                            "italic": True,
                        }).encode("utf-8")))
                        await self.on_finish()
                else:
                    # https://minecraft.wiki/w/Java_Edition_protocol/Packets#Disconnect_(login)
                    await send(0x00, byte_array(json.dumps({
                        "text": f"Server {self.name} is offline!", "color": "#beffaf",
                    }).encode("utf-8")))
            else:
                pass
                # print("unsupported intent;", intent)
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()
        await writer.wait_closed()

    async def start(self, port: int, host: str = "0.0.0.0"):
        if self.server is None:
            self.server = await asyncio.start_server(self.handle, host, port)

    async def stop(self):
        if self.server is not None:
            self.server.close()
            self.server = None