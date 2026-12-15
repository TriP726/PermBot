"""Local QR-code generation with no third-party data disclosure."""

import asyncio
import io

import discord
import qrcode
from discord import app_commands
from discord.ext import commands


class QRCode(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.hybrid_command(name="qr", aliases=["qrcode"], description="Generate a QR code locally from text or a URL.")
    @commands.cooldown(1, 3, commands.BucketType.user)
    @app_commands.describe(data="Text or URL to encode")
    async def qr(self, ctx: commands.Context, *, data: str) -> None:
        if not data.strip():
            raise commands.BadArgument("Provide text or a URL to encode.")
        if len(data.encode("utf-8")) > 2_000:
            raise commands.BadArgument("QR input is limited to 2,000 UTF-8 bytes.")

        def make_qr() -> io.BytesIO:
            code = qrcode.QRCode(version=None, error_correction=qrcode.constants.ERROR_CORRECT_M, box_size=8, border=4)
            code.add_data(data)
            code.make(fit=True)
            image = code.make_image(fill_color="black", back_color="white")
            output = io.BytesIO()
            image.save(output, format="PNG")
            output.seek(0)
            return output

        output = await asyncio.to_thread(make_qr)
        embed = discord.Embed(title="QR Code", description="Generated locally; your input was not sent to a QR service.", color=discord.Color.blurple())
        embed.set_image(url="attachment://qrcode.png")
        await ctx.send(embed=embed, file=discord.File(output, filename="qrcode.png"))



async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(QRCode(bot))
