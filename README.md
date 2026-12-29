# roompeq

**Room correction for Linux and Windows, in your terminal.** Measure your speakers with a microphone,
choose a target curve, and hear the corrected sound in all applications while the music
plays.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/tui-dark.png">
  <img alt="The roompeq terminal interface with the measured response, the target and the prediction" src="docs/tui-light.png">
</picture>

*A real desk setup. The gray line is the measurement, and the blue line is the prediction
with 10 filters per channel. The predicted RMS deviation from the target falls from 3.4 to
1.9 dB (left) and from 3.2 to 1.5 dB (right).*

## Why roompeq

- **Hear each change as you make it.** Move a slider, and new filters play about two seconds
  later. The music does not stop.
- **Compare fairly.** Space turns the EQ on and off, and both versions play at the same
  loudness. A louder version often seems better, even if it is not.
- **Test your own ears.** The built-in blind test tells you how probable your score is by
  guessing.
- **Check the result with the microphone.** The before and after test measures both
  versions at each position, before the microphone moves.
- **Measure without frustration.** A live level meter, a level check and clear instructions
  lead through the measurement. After a knock on the desk, only the disturbed sweep plays
  again.
- **Know your room.** See decay times, clarity, and the early reflections with their extra
  path in cm.
- **Correct only what an EQ can correct.** Room resonances get precise cuts. Narrow
  cancellations stay as they are, because a boost there costs headroom and helps at one
  point only.
- **Part of the system.** The EQ belongs to one output, so headphones stay unchanged. It
  runs in the filter service of PipeWire or in Equalizer APO, starts at login, and one
  command removes it.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/acoustics-dark.png">
  <img alt="Decay times, clarity and early reflections of the same room" src="docs/acoustics-light.png">
</picture>

## Quick start

A measurement needs a measurement microphone. An XLR microphone such as the Dayton Audio
EMM-6 also needs an audio interface with 48 V phantom power.

### Linux

You need PipeWire and WirePlumber 0.5 (smart filters) and Python 3.11 or newer.
roompeq is developed on PipeWire 1.6.12 and WirePlumber 0.5.21.

```sh
git clone https://github.com/zhengnanli/roompeq && cd roompeq
pip install .
roompeq devices                                    # find the names of your devices
roompeq measure before.npz --output Speakers --mic "Mono Input 1" --cal microphone.txt
roompeq tui before.npz                             # choose, listen, compare, save
```

The pixel plots need a terminal with the Kitty graphics protocol, for example Ghostty or
Kitty. Other terminals show the same curves with braille characters.

### Windows

You need Windows 10 or 11, 64-bit Python 3.11 or newer, and
[Equalizer APO](https://sourceforge.net/projects/equalizerapo/), which filters the sound of
all applications. Its installer asks for the outputs to filter: select your loudspeakers, and
restart Windows. A measurement also works without Equalizer APO.

```powershell
git clone https://github.com/zhengnanli/roompeq; cd roompeq
py -m pip install .
py -m roompeq devices
py -m roompeq measure before.npz --output "Speakers (Volt 2)" --mic "input 1" --cal microphone.txt
py -m roompeq tui before.npz
```

- Each input of an audio interface is a microphone of its own in the list.
- Windows Terminal 1.22 or newer shows the pixel plots (Sixel). Other terminals show braille
  characters.
- After its installation, the file `config.txt` of Equalizer APO contains a preamp of -6 dB and
  an example that boosts the bass. They also apply, and roompeq shows a note. Delete them in
  the Configuration Editor of Equalizer APO before you measure.
- roompeq adds one `Include` line to `config.txt`. `remove` deletes it again.
- Set the output to 48000 Hz in the sound settings. The filters are designed for this rate.
- Programs that use ASIO or WASAPI exclusive mode go around Equalizer APO.
- If roompeq is ended in the Task Manager, the EQ stays as it was at that moment. Start the
  terminal interface again and press Q to return to the saved EQ.

### Names and calibration

A part of a device name is sufficient. Without `--mic`, a list appears. Without `--cal`, the
microphone is assumed to be flat, and the treble correction is then less reliable:
`--f-high 5000`, or the setting "Upper limit", leaves the treble as it is.

## Terminal interface

A window of 130 columns or more shows both channels. The lower panel shows each filter and
their sum, and no correction applies in the shaded ranges. Nothing is permanent until you
press S. On exit, the last saved EQ is on.

| Key | Action |
|---|---|
| Space | EQ on or off |
| L | Loudness match of the comparison on or off |
| Tab | Show the left or the right channel |
| Arrow keys | Select and change a setting |
| S | Save the EQ |
| B | Blind test |
| A | Room acoustics |
| M | New measurement without EQ |
| V | Before and after test: measure without and with the EQ |
| R | Reset the settings |
| Q | Quit |

**Comparison.** The installed filter graph has two parallel paths, with and
without filters. Space changes only two mixer gains, so there is no restart and
no gap in the sound. On Windows, Equalizer APO loads the other path and fades to it
within about 10 ms. An EQ usually changes the loudness, and listeners tend to
prefer the louder of two sounds. The path without EQ is therefore attenuated to
the same loudness.

**Blind test.** Each of 12 trials plays the EQ or no EQ at random. Press 1 if you hear
the EQ (ON), or 2 if you do not (OFF). To compare before you answer, A plays the EQ,
B plays no EQ, Space switches between them, and X returns to the unknown one. The
result appears after the last trial, with the probability of the same or a better
score by guessing. With 10 or more correct answers, the probability is below 0.05.
With 2 or fewer, you hear a difference but mix up ON and OFF.

**Before and after test.** V, or the command `verify`, measures without and with
the EQ at each position before the microphone moves. A difference between the two
curves is therefore not caused by a different microphone position.

**Target curves.** The presets are combinations of a slope, a bass shelf and a
treble shelf. They are starting points for listening, not published standards. To
use a published curve, give its values in a file with `--target`.

## Measurement

Before a measurement:

1. Set the volume to the usual listening level. Do not change it between the
   measurements.
2. Turn off direct monitoring on the audio interface. Otherwise the microphone
   signal returns to the loudspeakers.
3. Place the microphone at the head position. The default is five positions. Keep
   them within about 20 cm of the first one.
4. Use the calibration file of the microphone's serial number.

The measurement screen shows the microphone level all the time and says what to do
next. It works as follows:

- A level check plays a short sweep that is 20 dB quieter than the measurement. If
  noise hides it, a second one is 10 dB louder. The check predicts the peak and the
  signal-to-noise ratio (SNR) of the measurement, and says what to correct.
- Before each position, the program waits until the room is quiet. The hands can
  leave the keyboard and the microphone.
- A sweep that clips or has an SNR below 15 dB, for example because of a knock,
  plays again. Only this sweep is repeated, up to two times.
- Each finished position is saved immediately. R repeats the last position, and F
  finishes with fewer positions.

The measurement sweeps play at -20 dBFS (`--level`).

## Commands

All steps also work without the terminal interface:

```sh
roompeq fit before.npz                             # design the filters and plot them
roompeq install before-left.txt before-right.txt --output Speakers
roompeq verify test.npz --output Speakers          # before and after test
roompeq acoustics test-off.npz --volume 30         # statistics of the room
roompeq remove --output Speakers
```

The default target of `fit` is a straight line of -0.5 dB per octave (`--tilt`). To match any
other curve, give a text file with columns of frequency and gain:

```sh
roompeq fit before.npz --target curve.txt
```

The filter files use the text format of Equalizer APO and AutoEQ, so `install`
also accepts files from those programs.

## Method

### Measurement

The program plays an exponential sine sweep $x$ of length $T$ from $f_1$ to $f_2$
through one channel at a time:

$$x(t) = \sin\left(\frac{2\pi f_1 T}{L}\left(e^{tL/T} - 1\right)\right), \qquad L = \ln\frac{f_2}{f_1}$$

The impulse response $h$ is the inverse Fourier transform of the regularized
quotient of the recording $Y$ and the sweep $X$:

$$H(f) = \frac{Y(f) X^*(f)}{|X(f)|^2 + \varepsilon(f)}$$

The harmonic distortion of the loudspeaker appears before the direct sound in
$h$, and the window removes most of it. The window $w_f$ starts from the direct
sound at $n_0$. Its length is 15 periods of the analyzed frequency, between 4 ms
and 500 ms. It keeps the room decay at low frequencies and mainly the direct
sound at high frequencies. With the sample rate $f_s$, the power response is

$$P(f) = \left|\sum_n h[n_0 + n] w_f[n] e^{-j2\pi fn/f_s}\right|^2$$

The level $M(f)$ in dB is the average of $P$ over the microphone positions,
minus the microphone calibration.

### Smoothing to the resolution of the ear

The ear does not resolve details that are narrower than an auditory filter. Its
equivalent rectangular bandwidth in Hz is (Glasberg and Moore, 1990)

$$B(f) = 24.7\left(\frac{4.37 f}{1000} + 1\right)$$

The program averages the power over a Gaussian window of the same bandwidth:

$$P_s(f) = \frac{\int 10^{M(\nu)/10} e^{-\pi(\nu - f)^2/B(f)^2} d\nu}{\int e^{-\pi(\nu - f)^2/B(f)^2} d\nu}$$

Room modes ring for a long time and need narrow filters, so they are not smoothed.
A weight $m(f)$ changes smoothly from 1 to 0 around $f_m$ = 300 Hz, and the smoothed
level replaces $M$ in the equations below (`--no-erb` turns it off):

$$m(f) = \sigma\left(4\log_2\frac{f_m}{f}\right), \qquad M \leftarrow m M + (1 - m) 10\log_{10}P_s$$

Here $\sigma(x) = 1/(1 + e^{-x})$ is the logistic function.

### Target curve

The target has a slope $a$ in dB per octave, a bass shelf $b$ and a treble shelf $c$
in dB:

$$T_0(f) = a\log_2\frac{f}{1000} + \frac{b}{1 + (f/120)^2} + \frac{c}{1 + (4000/f)^2}$$

A target file replaces the slope. At a low listening level the ear is less
sensitive to bass. Let $L(f, p)$ be the equal-loudness contour of ISO 226:2003,
which is the sound pressure level at frequency $f$ that is as loud as $p$ dB at
1 kHz. For a listening level $p$ below the reference $p_0$ = 80 phon, the target
receives the difference between the two contours, up to a constant:

$$T(f) = T_0(f) + L(f, p) - L(f, p_0)$$

The program cannot measure $p$, because a microphone without a level calibration
gives no absolute sound pressure. Enter an estimate, for example from a sound level
meter. The setting of 80 phon turns the compensation off.

### Wanted correction

$T(f)$ is shifted to the median level of the measurement between 300 Hz and
3 kHz. The wanted correction is

$$D(f) = \begin{cases} T(f) - M(f) & \text{for a cut} \\ \min\left(T(f) - M(f), \bar{D}(f), B\right) & \text{for a boost} \end{cases}$$

where $B$ is the largest boost (3 dB) and $\bar{D}$ is $T - M$ smoothed over one
octave and limited to positive values. A narrow dip is usually an interference
null. It depends on the position, and a boost there mainly costs headroom.
The smoothing limits such boosts. $D$ is zero outside the correction band,
which starts at the roll-off of the loudspeaker and ends at 10 kHz (`--f-high`).
$D$ is also zero where the SNR is below 15 dB.

### Filter model

Filter $k$ is a peaking biquad with center frequency $f_k$, gain $g_k$ in dB,
and quality factor $Q_k$. With $\omega = 2\pi f/f_s$, $\omega_k = 2\pi f_k/f_s$,
$A_k = 10^{g_k/40}$ and $\alpha_k = \sin\omega_k/(2Q_k)$, the transfer function of
the [Audio EQ Cookbook](https://www.w3.org/TR/audio-eq-cookbook/) is

$$H_k(z) = \frac{(1 + \alpha_k A_k) - 2\cos\omega_k z^{-1} + (1 - \alpha_k A_k) z^{-2}}{(1 + \alpha_k/A_k) - 2\cos\omega_k z^{-1} + (1 - \alpha_k/A_k) z^{-2}}$$

On the unit circle, multiply the numerator and the denominator by $e^{j\omega}$.
The numerator becomes $2(\cos\omega - \cos\omega_k) + 2j\alpha_k A_k\sin\omega$, and the
denominator has the same form with $\alpha_k/A_k$. The gain in dB is therefore

$$G_k(f) = 10\log_{10}\frac{(\cos\omega - \cos\omega_k)^2 + (\alpha_k A_k\sin\omega)^2}{(\cos\omega - \cos\omega_k)^2 + (\alpha_k\sin\omega/A_k)^2}$$

At $\omega = \omega_k$ the gain is $40\log_{10}A_k = g_k$. The program computes the
difference of cosines as a product, which stays accurate in single precision
when both frequencies are low:

$$\cos\omega - \cos\omega_k = -2\sin\frac{\omega + \omega_k}{2}\sin\frac{\omega - \omega_k}{2}$$

$G_k$ is differentiable in $f_k$, $g_k$ and $Q_k$, and filters in series add in dB.

### Parameter search

The program maps unbounded parameters $(u_k, v_k, s_k)$ to values
inside the limits:

$$f_k = f_\mathrm{lo}\left(\frac{f_\mathrm{hi}}{f_\mathrm{lo}}\right)^{\sigma(u_k)}$$

$$g_k = -C + (C + B)\sigma(v_k)$$

$$Q_k = Q_\mathrm{min}\left(\frac{Q_\mathrm{max}(f_k)}{Q_\mathrm{min}}\right)^{\sigma(s_k)}$$

Here $\sigma$ is the logistic function, $f_\mathrm{lo}$ and $f_\mathrm{hi}$ are the limits of the correction band, and
$C$ is the largest cut (15 dB). The limit $Q_\mathrm{max}$ changes smoothly from 8 to 2
around $f_m$ = 300 Hz. Narrow filters are allowed for room modes, but not at higher
frequencies, where the narrow structure changes with the position:

$$Q_\mathrm{max}(f) = 2 \cdot 4^{\sigma(4\log_2(f_m/f))}$$

The search minimizes the weighted squared error over 480 logarithmically spaced
frequencies $f_i$, plus a penalty on the gains:

$$J = \sum_i w_i\left(\sum_{k=1}^{K} G_k(f_i) - D(f_i)\right)^2 + \lambda\sum_{k=1}^{K}\sqrt{g_k^2 + \delta}$$

The weights $w_i$ sum to one. A frequency outside the band has one tenth of the
weight of a frequency inside it. The penalty ($\lambda$ = 0.002, $\delta$ = 0.01 dB²)
moves the gain of an unneeded filter toward zero, and filters below 0.3 dB are
then removed.

$J$ is not convex: a filter can stop at the wrong peak. The program therefore
runs the search from 32 random starts and takes the result with the lowest $J$.
The starts are denser where $|D|$ is large. JAX computes $\nabla J$ by automatic
differentiation, and the Adam optimizer in Optax takes 1500 steps with a cosine
learning rate schedule. All starts run in parallel with `vmap`.

The preamplifier gain is the negative of the largest combined gain of the two
channels. The EQ therefore does not raise the level of a sine wave at any
frequency.

### Loudness match

The program predicts the loudness difference for pink noise, which has equal power
in each octave. The ear divides the sound into frequency bands and compresses each band
before it adds them. The loudness of a band is therefore about its power to the 0.25, as
in ISO 532-1. A sum of the energy would instead follow a few narrow peaks, and the EQ
would sound louder after it cuts them. The sums include both channels and all
logarithmically spaced frequencies:

$$\Delta = \frac{10}{0.25}\log_{10}\frac{\sum_i w_i 10^{0.25 (H(f_i) + G(f_i))/10}}{\sum_i w_i 10^{0.25 H(f_i)/10}}$$

$H$ is the measured level minus the 80 phon contour, for the power in one auditory filter.
The weight $w_i = f_i / \mathrm{ERB}(f_i)$ counts the auditory filters per octave, and
$G$ is the total gain of the filters. The path without EQ plays at the preamplifier
gain plus $\Delta$. Music with a different spectrum can leave a small difference.

### Room acoustics

A in the terminal interface, or `roompeq acoustics test-off.npz --volume 30`, shows
statistics of the impulse responses $h$ in octave bands, averaged over the positions
and both channels. The energy decay curve is the backward integral of the squared
response (Schroeder, 1965):

$$E(t) = 10\log_{10}\frac{\int_t^\infty h^2(\tau) d\tau}{\int_0^\infty h^2(\tau) d\tau}$$

The integral stops where the response meets the noise, and the slope before this point
gives the remaining energy. A line through a part of $E$ gives the time for a decay of
60 dB: from 0 to -10 dB for the early decay time (EDT), from -5 to -25 dB for T20, and
from -5 to -35 dB for T30. A value is missing if the noise is less than 10 dB below its
range. The clarity compares the energy before and after $t_e$ = 50 ms or 80 ms:

$$C_{t_e} = 10\log_{10}\frac{\int_0^{t_e} h^2(\tau) d\tau}{\int_{t_e}^\infty h^2(\tau) d\tau}$$

With the volume $V$ in m³ and the decay time $T$ in s, the usual approximations are
$2000\sqrt{T/V}$ in Hz for the Schroeder frequency, $0.057\sqrt{V/T}$ in m for the
critical distance, and $0.161V/T$ in m² for the absorption area. Below the Schroeder
frequency, single room modes dominate the response. The early reflections are the
strongest peaks of the envelope between 1 and 20 ms at the first position. The extra
path in cm helps to find the surface that causes a reflection.

ISO 3382 requires an omnidirectional source for these quantities. The values here
belong to the loudspeakers and the listening position.

## Limits

- The EQ corrects the magnitude of the response. It does not invert the room
  impulse response. An inverse is valid at one position only, and the room
  response is generally not minimum phase, so a stable inverse needs a delay.
- The correction holds near the measured positions.
- The left and right channels are corrected separately. The program reports a
  level difference between them but does not correct it.

## Test

```sh
python3 test_roompeq.py
```

On Windows, also run `py test_roompeq_windows.py`. It replaces Equalizer APO, the room and
the microphone by a simulation. The end-to-end test of `test_roompeq.py` runs only on Linux
and needs a running PipeWire session. It replaces the
loudspeaker, room and microphone by a convolver between virtual devices, so it
makes no sound.
