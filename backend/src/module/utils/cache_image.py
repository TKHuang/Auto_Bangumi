import hashlib

from module.utils.poster_thumbs import make_thumbnail_of


def save_image(img, suffix):
    img_hash = hashlib.md5(img).hexdigest()[0:8]
    name = f"{img_hash}.{suffix}"
    image_path = f"data/posters/{name}"
    with open(image_path, "wb") as f:
        f.write(img)
    make_thumbnail_of(name)
    return f"posters/{name}"


def load_image(img_path):
    if img_path:
        with open(f"data/{img_path}", "rb") as f:
            return f.read()
    else:
        return None
