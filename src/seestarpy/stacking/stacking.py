from concurrent.futures import ProcessPoolExecutor
from glob import glob
from time import time
from pathlib import Path

from matplotlib import pyplot as plt
import numpy as np
from astropy.io import fits
import astroalign as aa

from seestarpy.stacking import sorting_utils as sort


def plot_raw_vs_stacked(stacked, img):
    # Plot the frames
    img_mean, stacked_mean = np.median(img), np.median(stacked)
    img_std, stacked_std = np.std(img), np.std(stacked)

    plt.subplot(121)
    plt.imshow(img, norm="log",
               vmin=img_mean - img_std * 0.03,
               vmax=img_mean + img_std * 0.03)
    plt.colorbar()
    plt.subplot(122)
    plt.imshow(stacked, norm="log",
               vmin=stacked_mean - stacked_std * 0.03,
               vmax=stacked_mean + stacked_std * 0.03)
    plt.colorbar()

    plt.show()


def get_astrometry_wcs(stacked_frame):
    from photutils.background import Background2D, MedianBackground
    from astropy.stats import sigma_clipped_stats
    from astropy.wcs import WCS
    from photutils.detection import DAOStarFinder
    from astroquery.astrometry_net import AstrometryNet
    bkg_box = 64
    n_sigma = 10.
    fwhm_pix = 3.
    bkg = Background2D(stacked_frame, (bkg_box, bkg_box),
                       bkg_estimator=MedianBackground())
    data_sub = stacked_frame - bkg.background
    _, _, std = sigma_clipped_stats(data_sub, sigma=3.0)
    threshold = n_sigma * std
    finder = DAOStarFinder(fwhm=fwhm_pix, threshold=threshold)
    tbl = finder(data_sub)
    tbl.sort("flux")
    tbl.reverse()
    print(len(tbl), tbl)
    x = np.array(tbl["xcentroid"], dtype=float)
    y = np.array(tbl["ycentroid"], dtype=float)
    ny, nx = stacked_frame.shape
    ast = AstrometryNet()
    ast.api_key = "yiybojslvtrhfigw"
    wcs_header = ast.solve_from_source_list(
        x, y, nx, ny,
        solve_timeout=300,  # seconds allowed for the remote solve
        # Optional but helpful hints you can uncomment if you know them:
        scale_units="arcsecperpix",
        scale_lower=2.0, scale_upper=2.5,
        # parity=2,  # 0/1/2 depending on flips; 2 = don't care
    )
    return wcs_header

def _align_frame(args):
    fname, ref_sources = args

    frame_img = fits.getdata(fname)
    frame_sources = aa._find_sources(frame_img)
    tf = aa.find_transform(frame_sources, ref_sources)[0]
    aligned, mask = aa.apply_transform(tf, frame_img, frame_img)

    return aligned, mask


def make_chunk_frames():
    dir_name_in = "D:/Seestar/M 45_sub/"
    dir_name_out = Path("D:/Seestar/M 45_sub/out")
    files = glob(f"{dir_name_in}*.fit")

    # Generate a dict for grouping the files in a subs-folder
    groups = sort.group_filenames_by_15min_chunk_ymd(files)
    groups = {key: sort.group_files_by_pointing_coords(val)
              for key, val in groups.items()}

    print(f"Stacking files in {dir_name_in}")
    print(f"# groups in folder: {len(groups.keys())}")
    print(f"# stacks to be generated: {np.sum([len(group.keys()) for group in groups.values()])}")

    for chunk_time in groups:
        for coord_str in groups[chunk_time]:
            fname_list = groups[chunk_time][coord_str]
            ref_i = len(fname_list) // 2
            ref_fname = fname_list[ref_i]
            with fits.open(ref_fname) as f:
                ref_hdr = f[0].header
                ref_img = f[0].data
                ref_sources = aa._find_sources(ref_img)

            # There is no useful speed up after 4 works as the bottleneck is I/O
            max_workers = 4
            start = time()
            with ProcessPoolExecutor(max_workers=max_workers) as executor:
                results = executor.map(_align_frame,
                                       [(fname, ref_sources)
                                        for fname in fname_list])
            print(max_workers, time() - start)

            frames, masks = zip(*results)

            stack_frames = np.stack(list(frames), axis=0)
            stack_masks = np.invert(np.stack(list(masks), axis=0))

            sigma_clip = 3.
            combine = "median"
            if sigma_clip is not None and stack_frames.shape[0] > 1:
                mu = np.nanmean(stack_frames, axis=0)
                sd = np.nanstd(stack_frames, axis=0)
                lo = mu - sigma_clip * sd
                hi = mu + sigma_clip * sd
                stack = np.where((stack_frames < lo) | (stack_frames > hi), np.nan, stack_frames)

            if combine == "median":
                stacked_frame = np.nanmedian(stack, axis=0)
            elif combine == "mean":
                stacked_frame = np.nanmean(stack, axis=0)
            else:
                raise ValueError("combine must be 'median' or 'mean'")


            # stacked_frame = np.median(stack_frames, axis=0)
            stacked_mask = np.sum(stack_masks, axis=0)

            plot_raw_vs_stacked(stacked_frame, ref_img)

            raise ValueError()


            wcs_header = get_astrometry_wcs(stacked_frame)

            chunk_fits = fits.HDUList(
                [fits.PrimaryHDU(header=ref_hdr),
                 fits.ImageHDU(data=stacked_frame, header=wcs_header),
                 fits.ImageHDU(data=stacked_mask, header=wcs_header)
                 ])

            chunk_fname = Path(f"{coord_str}_{chunk_time}.fits")
            chunk_fits.writeto(dir_name_out / chunk_fname)




if __name__ == "__main__":
    make_chunk_frames()