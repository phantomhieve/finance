import os
import logging

from django import forms
from django.core.files.uploadedfile import UploadedFile
from pillow_heif import register_heif_opener

from .models import JewelleryItem

logger = logging.getLogger(__name__)
register_heif_opener()

# Upload hardening: cap size and restrict to a small set of raster image
# formats. We validate both the extension AND the real decoded format so a
# renamed/polyglot file can't slip through.
MAX_PHOTO_BYTES = 5 * 1024 * 1024  # 5 MB
MAX_PHOTO_PIXELS = 40_000_000      # 40 MP decompression-bomb guard
ALLOWED_PHOTO_EXTENSIONS = {'.jpg', '.jpeg', '.png', '.webp', '.gif', '.heic', '.heif'}
ALLOWED_PHOTO_FORMATS = {'JPEG', 'PNG', 'WEBP', 'GIF', 'HEIF'}


class JewelleryItemForm(forms.ModelForm):
    class Meta:
        model = JewelleryItem
        exclude = ['group', 'purchase_date', 'purchase_price', 'created_at', 'updated_at']
        widgets = {
            'notes': forms.Textarea(attrs={'rows': 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for optional in ('notes', 'purity', 'photo'):
            self.fields[optional].required = False

    def clean_weight_grams(self):
        """Coerce blank/None → 0 so the NOT NULL DB column is never sent NULL."""
        from decimal import Decimal
        val = self.cleaned_data.get('weight_grams')
        if val is None:
            return Decimal('0')
        if val < 0:
            raise forms.ValidationError('Weight in grams cannot be negative.')
        return val

    def clean_photo(self):
        photo = self.cleaned_data.get('photo')
        # Empty (None) or cleared (False) — nothing to validate.
        if not photo:
            return photo
        # Only validate freshly uploaded files; an unchanged edit re-submits the
        # already-stored FieldFile, which we trust.
        if not isinstance(photo, UploadedFile):
            return photo

        if photo.size > MAX_PHOTO_BYTES:
            raise forms.ValidationError('Image is too large (maximum 5 MB).')

        ext = os.path.splitext(photo.name or '')[1].lower()
        if ext not in ALLOWED_PHOTO_EXTENSIONS:
            raise forms.ValidationError(
                'Unsupported file type. Upload a JPG, PNG, WEBP, GIF or HEIC image.'
            )

        # Decode with Pillow to confirm it is genuinely an image of an allowed
        # format (defends against polyglots and mislabelled extensions).
        # Check pixel dimensions and format BEFORE verify() to stop decompression
        # bombs early; capture metadata before verify() consumes the image object.
        try:
            from PIL import Image, ImageOps

            photo.seek(0)
            image = Image.open(photo)
            fmt = image.format
            w, h = image.size
        except Exception:
            raise forms.ValidationError('The uploaded file is not a valid image.')

        if w <= 0 or h <= 0 or (w * h) > MAX_PHOTO_PIXELS:
            raise forms.ValidationError('Image dimensions are too large.')

        if fmt not in ALLOWED_PHOTO_FORMATS:
            raise forms.ValidationError('Unsupported image format.')

        try:
            image.verify()
        except Exception:
            raise forms.ValidationError('The uploaded file is not a valid image.')

        # GIF carries no EXIF and may be animated; preserve original bytes after verify.
        if fmt == 'GIF':
            photo.seek(0)
            return photo

        # Re-encode JPEG/PNG/WEBP/HEIF via Pillow after applying EXIF orientation so
        # GPS/camera EXIF metadata is stripped (and HEIC/HEIF is converted to JPEG).
        from io import BytesIO
        from django.core.files.uploadedfile import InMemoryUploadedFile

        if fmt == 'HEIF' or ext in ('.heic', '.heif'):
            out_fmt, out_ext, out_ctype = 'JPEG', '.jpg', 'image/jpeg'
        elif fmt == 'PNG':
            out_fmt, out_ext, out_ctype = 'PNG', '.png', 'image/png'
        elif fmt == 'WEBP':
            out_fmt, out_ext, out_ctype = 'WEBP', '.webp', 'image/webp'
        else:
            out_fmt, out_ext, out_ctype = 'JPEG', '.jpg', 'image/jpeg'

        try:
            photo.seek(0)
            with Image.open(photo) as img:
                img = ImageOps.exif_transpose(img)
                if out_fmt == 'JPEG':
                    if img.mode != 'RGB':
                        img = img.convert('RGB')
                    save_kwargs = {'format': 'JPEG', 'quality': 85}
                elif out_fmt == 'WEBP':
                    if img.mode not in ('RGB', 'RGBA'):
                        img = img.convert('RGBA' if 'A' in img.mode else 'RGB')
                    save_kwargs = {'format': 'WEBP', 'quality': 85}
                else:
                    save_kwargs = {'format': 'PNG'}

                output = BytesIO()
                img.save(output, **save_kwargs)
                output.seek(0)

            new_filename = os.path.splitext(photo.name or 'photo')[0] + out_ext
            return InMemoryUploadedFile(
                file=output,
                field_name='photo',
                name=new_filename,
                content_type=out_ctype,
                size=output.getbuffer().nbytes,
                charset=None,
            )
        except Exception as e:
            logger.exception("Failed to sanitize uploaded photo")
            raise forms.ValidationError("Could not process the uploaded image.") from e
